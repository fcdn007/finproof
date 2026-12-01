"""长期记忆：跨会话保存对话事实，并按需召回。

两种后端，接口一致（``MemoryStore``）：

- ``ElasticsearchMemoryStore``：生产用法。索引里 ``text`` 字段优先用 IK 分词
  （``ik_max_word``，检索用 ``ik_smart``），中文召回明显好于按字切分；ES 不可用时
  自动降级，不会让上层报错。
- ``SQLiteMemoryStore``：零依赖兜底。用 FTS5 + 项目自己的 CJK 二元组分词
  （``indexing.tokenization.tokenize_for_bm25``），离线也能跑。

``build_memory_store("auto")`` 会先探活 ES，连不上就用 SQLite，并打印一次提示。
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional

import requests

from finproof.indexing.tokenization import tokenize_for_bm25

DEFAULT_ES_URL = os.getenv("ES_URL", "http://localhost:9200")
DEFAULT_INDEX = os.getenv("FINPROOF_MEMORY_INDEX", "finproof_memory")
DEFAULT_SQLITE_PATH = (
    Path(__file__).resolve().parents[3] / "data" / "stock_data" / "memory" / "long_term.db"
)


def _escape_like(value: str) -> str:
    """转义 LIKE 通配符，保证 session_prefix 过滤不会把 ``%``/``_`` 当通配。"""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

def _epoch_millis(value) -> int:
    """把各种时间表示归一成 ES ``date`` 能直接吃的 epoch 毫秒。

    ``time.time()`` 是秒级 float，``json.dumps`` 会写成 ``1.7960431035e+09`` 这种
    科学计数法，ES 的 ``date`` 解析器会直接 400 掉整条文档（实测踩过）。
    """
    if isinstance(value, datetime):
        return int(value.timestamp() * 1000)
    if isinstance(value, (int, float)):
        v = float(value)
        return int(v * 1000) if v < 1e11 else int(v)  # <1e11 视为秒，否则视为毫秒
    if isinstance(value, str):
        try:
            return int(datetime.fromisoformat(value).timestamp() * 1000)
        except ValueError:
            pass
    return int(time.time() * 1000)


_IK_MAPPING = {
    "mappings": {
        "properties": {
            "session_id": {"type": "keyword"},
            "turn_id": {"type": "keyword"},
            "msg_id": {"type": "keyword"},
            "ts": {"type": "date"},
            "role": {"type": "keyword"},
            "kind": {"type": "keyword"},
            "company": {"type": "keyword"},
            "text": {
                "type": "text",
                "analyzer": "ik_max_word",
                "search_analyzer": "ik_smart",
                "fields": {"raw": {"type": "keyword", "ignore_above": 512}},
            },
        }
    }
}

_STANDARD_MAPPING = json.loads(json.dumps(_IK_MAPPING))
_STANDARD_MAPPING["mappings"]["properties"]["text"] = {
    "type": "text",
    "analyzer": "standard",
    "fields": {"raw": {"type": "keyword", "ignore_above": 512}},
}


@dataclass
class MemoryHit:
    """一条被召回的记忆。"""

    text: str
    score: float = 0.0
    session_id: str = ""
    role: str = ""
    ts: float = 0.0
    msg_id: str = ""
    meta: Dict = field(default_factory=dict)

    def to_dict(self) -> Dict:
        return {
            "text": self.text,
            "score": self.score,
            "session_id": self.session_id,
            "role": self.role,
            "ts": self.ts,
            "msg_id": self.msg_id,
            "meta": self.meta,
        }


class MemoryStore:
    """长期记忆后端接口。"""

    name = "base"

    def available(self) -> bool:
        return True

    def index_turns(self, session_id: str, turns: Iterable[Dict]) -> int:
        raise NotImplementedError

    def search(
        self,
        query: str,
        session_id: Optional[str] = None,
        top_k: int = 5,
        session_prefix: Optional[str] = None,
    ) -> List[MemoryHit]:
        raise NotImplementedError

    def count(self) -> int:
        raise NotImplementedError

    def delete_session(self, session_id: str) -> int:
        raise NotImplementedError

    def close(self) -> None:
        pass


# --------------------------------------------------------------------------
# Elasticsearch
# --------------------------------------------------------------------------
class ElasticsearchMemoryStore(MemoryStore):
    """基于 ES 的长期记忆。

    不依赖 ``elasticsearch`` 客户端，直接用 requests 打 HTTP：本项目的用量很小
    （每轮一次 bulk + 一次 search），少一个重依赖。
    """

    name = "elasticsearch"

    def __init__(
        self,
        url: str = DEFAULT_ES_URL,
        index: str = DEFAULT_INDEX,
        timeout: float = 5.0,
    ) -> None:
        self.url = url.rstrip("/")
        self.index = index
        self.timeout = timeout
        self._ready = False
        self._analyzer = "ik_max_word"
        self._probe_error = ""

    # ---------- 探活 / 建索引 ----------
    def available(self) -> bool:
        try:
            res = requests.get(self.url, timeout=2.0)
            if res.status_code < 500:
                self._ensure_index()
                return self._ready
            self._probe_error = f"HTTP {res.status_code}"
        except Exception as exc:  # noqa: BLE001
            self._probe_error = f"{type(exc).__name__}: {exc}"
        return False

    def _ensure_index(self) -> None:
        base = f"{self.url}/{self.index}"
        res = requests.head(base, timeout=self.timeout)
        if res.status_code == 200:
            self._ready = True
            return
        # 先按 IK 建；没装 IK 插件时 ES 会报 mapper_parsing_exception，退回 standard
        for mapping in (_IK_MAPPING, _STANDARD_MAPPING):
            res = requests.put(base, json=mapping, timeout=self.timeout)
            if res.status_code in (200, 201):
                self._analyzer = "ik_max_word" if mapping is _IK_MAPPING else "standard"
                self._ready = True
                return
        self._probe_error = f"建索引失败: HTTP {res.status_code} {res.text[:200]}"

    @property
    def analyzer(self) -> str:
        return self._analyzer

    @property
    def probe_error(self) -> str:
        return self._probe_error

    # ---------- 写入 ----------
    def index_turns(self, session_id: str, turns: Iterable[Dict]) -> int:
        if not self._ready:
            return 0
        lines: List[str] = []
        count = 0
        for turn in turns:
            doc = {
                "session_id": session_id,
                "turn_id": turn.get("turn_id") or f"{session_id}-{int(time.time() * 1000)}-{count}",
                "msg_id": turn.get("msg_id", ""),
                "ts": _epoch_millis(turn.get("ts")),
                "role": turn.get("role", "user"),
                "kind": turn.get("kind", "turn"),
                "company": turn.get("company", ""),
                "text": turn.get("text", ""),
            }
            if not doc["text"]:
                continue
            lines.append(json.dumps({"index": {"_index": self.index}}))
            lines.append(json.dumps(doc, ensure_ascii=False))
            count += 1
        if not count:
            return 0
        body = ("\n".join(lines) + "\n").encode("utf-8")
        res = requests.post(
            f"{self.url}/_bulk",
            data=body,
            headers={"Content-Type": "application/x-ndjson"},
            timeout=self.timeout * 2,
        )
        if res.status_code >= 300:
            raise RuntimeError(f"ES 写入失败: HTTP {res.status_code} {res.text[:200]}")
        written = self._bulk_ok(res, count)
        requests.post(f"{self.url}/{self.index}/_refresh", timeout=self.timeout)
        return written

    @staticmethod
    def _bulk_ok(res, expected: int) -> int:
        """统计 bulk 真正写入成功的条数；有失败就打印原因（ES 的 bulk 即使全失败也回 200）。"""
        try:
            payload = res.json()
        except ValueError:
            return 0
        items = [it.get("index", {}) for it in payload.get("items") or []]
        ok = sum(1 for it in items if int(it.get("status") or 0) < 300)
        if expected and ok < expected:
            first = next((it for it in items if int(it.get("status") or 0) >= 300), {})
            reason = (first.get("error") or {}).get("reason", "")
            print(f"[记忆] ES 写入部分失败：成功 {ok}/{expected} 条；示例原因：{reason[:160]}")
        return ok

    # ---------- 检索 ----------
    def search(
        self,
        query: str,
        session_id: Optional[str] = None,
        top_k: int = 5,
        session_prefix: Optional[str] = None,
    ) -> List[MemoryHit]:
        if not self._ready or not query.strip():
            return []
        body: Dict = {
            "size": top_k,
            "query": {
                "bool": {
                    "must": [{"multi_match": {"query": query, "fields": ["text"], "type": "best_fields"}}],
                }
            },
        }
        if session_prefix:
            body["query"]["bool"]["filter"] = [
                {"prefix": {"session_id": session_prefix}}
            ]
        elif session_id:
            body["query"]["bool"]["filter"] = [
                {"term": {"session_id": session_id}}
            ]
        res = requests.post(f"{self.url}/{self.index}/_search", json=body, timeout=self.timeout)
        if res.status_code >= 300:
            return []
        hits = []
        for hit in res.json().get("hits", {}).get("hits", []):
            src = hit.get("_source", {})
            hits.append(
                MemoryHit(
                    text=src.get("text", ""),
                    score=float(hit.get("_score") or 0.0),
                    session_id=src.get("session_id", ""),
                    role=src.get("role", ""),
                    ts=float(src.get("ts") or 0) / 1000.0,  # ES 存毫秒，对外统一秒
                    msg_id=src.get("msg_id", ""),
                    meta={"kind": src.get("kind", "turn")},
                )
            )
        return hits

    def count(self) -> int:
        if not self._ready:
            return 0
        res = requests.get(f"{self.url}/{self.index}/_count", timeout=self.timeout)
        if res.status_code != 200:
            return 0
        return int(res.json().get("count") or 0)

    def delete_session(self, session_id: str) -> int:
        if not self._ready:
            return 0
        body = {"query": {"term": {"session_id": session_id}}}
        res = requests.post(
            f"{self.url}/{self.index}/_delete_by_query?refresh=true",
            json=body,
            timeout=self.timeout * 2,
        )
        if res.status_code >= 300:
            return 0
        return int(res.json().get("deleted") or 0)

    def close(self) -> None:
        pass


# --------------------------------------------------------------------------
# SQLite + FTS5
# --------------------------------------------------------------------------
class SQLiteMemoryStore(MemoryStore):
    """FTS5 兜底实现。

    写入时把原文用 ``tokenize_for_bm25`` 切成空格分隔的 token 存进 ``tokens`` 列，
    检索时对查询做同样切分再 ``MATCH``，中文召回与项目自带的 BM25 保持一致。
    """

    name = "sqlite"

    def __init__(self, path: Path = DEFAULT_SQLITE_PATH) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path))
        self._fts = True
        try:
            self._conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS memory USING fts5("
                "tokens, text, session_id UNINDEXED, role UNINDEXED, ts UNINDEXED, "
                "kind UNINDEXED, tokenize='unicode61')"
            )
        except sqlite3.OperationalError:
            # 极少数构建没带 FTS5：退回普通表 + LIKE
            self._fts = False
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS memory ("
                "tokens TEXT, text TEXT, session_id TEXT, role TEXT, ts REAL, kind TEXT)"
            )
        # FTS5 虚拟表不支持 ADD COLUMN，编号放侧表按 rowid 关联
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS memory_ids (rowid INTEGER PRIMARY KEY, msg_id TEXT)"
        )
        self._conn.commit()

    def available(self) -> bool:
        return True

    def index_turns(self, session_id: str, turns: Iterable[Dict]) -> int:
        rows = []
        for turn in turns:
            text = turn.get("text", "")
            if not text:
                continue
            rows.append(
                (
                    " ".join(tokenize_for_bm25(text)),
                    text,
                    session_id,
                    turn.get("role", "user"),
                    float(turn.get("ts") or time.time()),
                    turn.get("kind", "turn"),
                    turn.get("msg_id", ""),
                )
            )
        if not rows:
            return 0
        written = 0
        for row in rows:
            cursor = self._conn.execute(
                "INSERT INTO memory (tokens, text, session_id, role, ts, kind) VALUES (?,?,?,?,?,?)",
                row[:6],
            )
            msg_id = row[6] if len(row) > 6 else ""
            if msg_id:
                self._conn.execute(
                    "INSERT OR REPLACE INTO memory_ids (rowid, msg_id) VALUES (?,?)",
                    (cursor.lastrowid, msg_id),
                )
            written += 1
        self._conn.commit()
        return written

    def search(
        self,
        query: str,
        session_id: Optional[str] = None,
        top_k: int = 5,
        session_prefix: Optional[str] = None,
    ) -> List[MemoryHit]:
        tokens = tokenize_for_bm25(query)
        if not tokens:
            return []
        if self._fts:
            match = " OR ".join(f'"{t}"' for t in tokens)
            sql = "SELECT rowid, text, session_id, role, ts, kind, bm25(memory) AS s FROM memory WHERE memory MATCH ?"
            params: List = [match]
            if session_prefix:
                sql += " AND session_id LIKE ? ESCAPE '\\'"
                params.append(_escape_like(session_prefix) + "%")
            elif session_id:
                sql += " AND session_id = ?"
                params.append(session_id)
            sql += " ORDER BY s LIMIT ?"
            params.append(top_k)
            try:
                rows = self._conn.execute(sql, params).fetchall()
            except sqlite3.OperationalError:
                rows = []
        else:
            like = f"%{query[:40]}%"
            sql = "SELECT rowid, text, session_id, role, ts, kind, 0 FROM memory WHERE text LIKE ?"
            params = [like]
            if session_prefix:
                sql += " AND session_id LIKE ? ESCAPE '\\'"
                params.append(_escape_like(session_prefix) + "%")
            elif session_id:
                sql += " AND session_id = ?"
                params.append(session_id)
            sql += " LIMIT ?"
            params.append(top_k)
            rows = self._conn.execute(sql, params).fetchall()
        msg_ids = self._msg_ids([r[0] for r in rows])
        return [
            MemoryHit(
                text=r[1],
                score=float(-(r[6] or 0.0)),
                session_id=r[2] or "",
                role=r[3] or "",
                ts=float(r[4] or 0.0),
                msg_id=msg_ids.get(r[0], ""),
                meta={"kind": r[5] or "turn"},
            )
            for r in rows
        ]

    def _msg_ids(self, rowids: List[int]) -> Dict[int, str]:
        """批量取 rowid → msg_id 映射（编号侧表）。"""
        if not rowids:
            return {}
        marks = ",".join("?" * len(rowids))
        try:
            rows = self._conn.execute(
                f"SELECT rowid, msg_id FROM memory_ids WHERE rowid IN ({marks})", rowids
            ).fetchall()
        except sqlite3.Error:
            return {}
        return {int(r[0]): r[1] or "" for r in rows}

    def count(self) -> int:
        try:
            return int(self._conn.execute("SELECT COUNT(*) FROM memory").fetchone()[0])
        except sqlite3.Error:
            return 0

    def delete_session(self, session_id: str) -> int:
        try:
            rowids = [
                int(r[0])
                for r in self._conn.execute(
                    "SELECT rowid FROM memory WHERE session_id = ?", (session_id,)
                ).fetchall()
            ]
            self._conn.execute("DELETE FROM memory WHERE session_id = ?", (session_id,))
            if rowids:
                marks = ",".join("?" * len(rowids))
                self._conn.execute(f"DELETE FROM memory_ids WHERE rowid IN ({marks})", rowids)
            self._conn.commit()
            return len(rowids)
        except sqlite3.Error:
            return 0

    def close(self) -> None:
        try:
            self._conn.close()
        except sqlite3.Error:
            pass


def build_memory_store(prefer: str = "auto", **kwargs) -> MemoryStore:
    """按偏好构建长期记忆后端。

    :param prefer: ``auto`` | ``es`` | ``sqlite``
    """
    prefer = (prefer or "auto").lower()
    if prefer in ("es", "elasticsearch"):
        store = ElasticsearchMemoryStore(**kwargs)
        if not store.available():
            raise RuntimeError(
                f"Elasticsearch 不可用（{store.probe_error or '连接失败'}）。"
                f"请确认 {store.url} 已启动，或改用 prefer='sqlite'。"
            )
        return store
    if prefer == "auto":
        store = ElasticsearchMemoryStore()
        if store.available():
            return store
        print(
            f"[memory] Elasticsearch 不可用（{store.probe_error or '连接失败'}），"
            f"长期记忆降级为 SQLite：{DEFAULT_SQLITE_PATH}"
        )
        return SQLiteMemoryStore(**kwargs)
    return SQLiteMemoryStore(**kwargs)
