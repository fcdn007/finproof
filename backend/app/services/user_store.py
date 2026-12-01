"""SQLite 用户存储：多用户账户的持久层。

刻意不引入 ORM：单文件 SQLite + WAL + 进程内锁即可满足本项目的用户量级，
且和长期记忆的 SQLite 降级策略一致（零新依赖）。
"""
from __future__ import annotations

import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from app.core.config import get_settings


@dataclass
class User:
    id: str
    email: str
    full_name: Optional[str]
    hashed_password: str
    role: str
    is_active: bool
    created_at: float


class UserStore:
    def __init__(self, path: Optional[Path] = None) -> None:
        settings = get_settings()
        base = path or (settings.data_root / "auth")
        base.mkdir(parents=True, exist_ok=True)
        self.path = base / "users.db"
        # RLock：create() 内部会再调用 count()，非重入锁会死锁
        self._lock = threading.RLock()
        # 单连接 + 显式锁：FastAPI 多线程下 check_same_thread=False 是必须的
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                email TEXT NOT NULL UNIQUE,
                full_name TEXT,
                hashed_password TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'user',
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL
            )
            """
        )
        self._conn.commit()

    # ── 查询 ──────────────────────────────────────────────────────
    def _row_to_user(self, row: sqlite3.Row) -> User:
        return User(
            id=row["id"],
            email=row["email"],
            full_name=row["full_name"],
            hashed_password=row["hashed_password"],
            role=row["role"],
            is_active=bool(row["is_active"]),
            created_at=row["created_at"],
        )

    def _get(self, where: str, params: tuple) -> Optional[User]:
        self._conn.row_factory = sqlite3.Row
        row = self._conn.execute(f"SELECT * FROM users WHERE {where}", params).fetchone()
        return self._row_to_user(row) if row else None

    def get_by_email(self, email: str) -> Optional[User]:
        with self._lock:
            return self._get("email = ?", (email,))

    def get_by_id(self, user_id: str) -> Optional[User]:
        with self._lock:
            return self._get("id = ?", (user_id,))

    def count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM users").fetchone()
            return int(row[0])

    def list(self) -> List[User]:
        with self._lock:
            self._conn.row_factory = sqlite3.Row
            rows = self._conn.execute("SELECT * FROM users ORDER BY created_at ASC").fetchall()
            return [self._row_to_user(r) for r in rows]

    # ── 写入 ──────────────────────────────────────────────────────
    def create(self, email: str, hashed_password: str, full_name: Optional[str] = None, role: str = "user") -> User:
        user_id = str(uuid.uuid4())
        now = time.time()
        with self._lock:
            # 第一个注册用户自动成为管理员，避免开局无管理员可管理
            effective_role = "admin" if self.count() == 0 else role
            self._conn.execute(
                "INSERT INTO users (id, email, full_name, hashed_password, role, is_active, created_at) "
                "VALUES (?, ?, ?, ?, ?, 1, ?)",
                (user_id, email, full_name, hashed_password, effective_role, now),
            )
            self._conn.commit()
        return self.get_by_id(user_id)  # type: ignore[return-value]

    def update(self, user_id: str, *, is_active: Optional[bool] = None, role: Optional[str] = None,
               full_name: Optional[str] = None) -> Optional[User]:
        sets: List[str] = []
        params: List[object] = []
        if is_active is not None:
            sets.append("is_active = ?")
            params.append(1 if is_active else 0)
        if role is not None:
            sets.append("role = ?")
            params.append(role)
        if full_name is not None:
            sets.append("full_name = ?")
            params.append(full_name)
        if not sets:
            return self.get_by_id(user_id)
        params.append(user_id)
        with self._lock:
            self._conn.execute(f"UPDATE users SET {', '.join(sets)} WHERE id = ?", params)
            self._conn.commit()
        return self.get_by_id(user_id)

    def close(self) -> None:
        with self._lock:
            self._conn.close()
