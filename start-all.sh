#!/usr/bin/env bash
# 一键启动全部服务：Elasticsearch（记忆库，可选）+ FastAPI 后端(:8000) + Next.js 前端(:3000)
# 用法:
#   ./start-all.sh            # 启动全部（前端 dev 模式）
#   ./start-all.sh --setup    # 首次使用：创建 .venv + 装后端/前端依赖
#   ./start-all.sh --prod     # 前端用生产模式（next build && next start）
#   ./start-all.sh --no-es    # 跳过 Elasticsearch（长期记忆自动降级 SQLite FTS5）
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOGS="$ROOT/logs"
API_PORT=8000
WEB_PORT=3000
mkdir -p "$LOGS"

SETUP=0; PROD=0; NO_ES=0
for arg in "$@"; do
  case "$arg" in
    --setup) SETUP=1 ;;
    --prod)  PROD=1 ;;
    --no-es) NO_ES=1 ;;
    -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
    *) echo "未知参数: $arg（可选 --setup / --prod / --no-es / --help）" >&2; exit 2 ;;
  esac
done

# ---------- Python 解释器 ----------
PY=""
if [ -x "$ROOT/.venv/bin/python" ]; then
  PY="$ROOT/.venv/bin/python"
elif command -v python3.12 >/dev/null 2>&1; then
  PY="$(command -v python3.12)"
elif command -v python3 >/dev/null 2>&1; then
  PY="$(command -v python3)"
else
  echo "[错误] 未找到 Python（项目要求 >=3.12）。" >&2
  exit 1
fi
echo "[0/4] Python: $PY"
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)' >/dev/null 2>&1; then
  echo "[错误] Python 版本需 >=3.11（当前：$("$PY" --version 2>&1)）。" >&2
  exit 1
fi

# ---------- 首次安装 ----------
if [ "$SETUP" = 1 ]; then
  echo "[setup] 重建 .venv 并安装依赖（requirements + uvicorn + 本包可编辑安装）…"
  "$PY" -m venv "$ROOT/.venv"
  PY="$ROOT/.venv/bin/python"
  "$PY" -m pip install --upgrade pip
  "$PY" -m pip install -r "$ROOT/requirements.txt" "uvicorn[standard]"
  "$PY" -m pip install -e "$ROOT"
  if [ ! -d "$ROOT/web/node_modules" ]; then
    echo "[setup] 安装前端依赖（npm install）…"
    (cd "$ROOT/web" && npm install)
  fi
fi

# ---------- 依赖自检 ----------
if ! "$PY" -c "import uvicorn, fastapi" >/dev/null 2>&1; then
  echo "[错误] 当前 Python 缺少后端依赖（uvicorn / fastapi）。首次使用请运行：" >&2
  echo "    ./start-all.sh --setup" >&2
  echo "  或手动: $PY -m pip install -r $ROOT/requirements.txt \"uvicorn[standard]\"" >&2
  exit 1
fi
if [ ! -d "$ROOT/web/node_modules" ]; then
  echo "[错误] 缺少前端依赖 web/node_modules。首次使用请运行：" >&2
  echo "    ./start-all.sh --setup" >&2
  echo "  或手动: cd $ROOT/web && npm install" >&2
  exit 1
fi
if [ ! -f "$ROOT/.env" ]; then
  echo "[警告] 未找到 $ROOT/.env：请 cp .env.example .env 并填入 MINERU_API_KEY / DASHSCOPE_API_KEY"
fi

# ---------- 端口预检（先失败，避免半套服务） ----------
for p in "$API_PORT" "$WEB_PORT"; do
  if curl -s -o /dev/null -m 2 "http://127.0.0.1:$p"; then
    echo "[错误] 端口 $p 已被占用（可能是旧实例）。请先停止占用进程再运行本脚本。" >&2
    exit 1
  fi
done

# ---------- Elasticsearch（可选，长期记忆后端） ----------
if [ "$NO_ES" = 0 ] && command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  if docker ps --format '{{.Names}}' | grep -qx 'ragcy-es'; then
    echo "[1/4] Elasticsearch: 已在运行（ragcy-es）"
  elif docker ps -a --format '{{.Names}}' | grep -qx 'ragcy-es'; then
    echo "[1/4] Elasticsearch: 启动已有容器 ragcy-es"
    docker start ragcy-es >/dev/null
  else
    echo "[1/4] Elasticsearch: 新建容器 ragcy-es（无 IK 插件；原容器挂载过 E:/elasticsearch-8.15.3/plugins/ik）"
    docker run -d --name ragcy-es -p 9200:9200 \
      -e discovery.type=single-node -e xpack.security.enabled=false \
      -e "ES_JAVA_OPTS=-Xms2g -Xmx2g" \
      docker.elastic.co/elasticsearch/elasticsearch:8.15.3 >/dev/null
  fi
  READY=0
  for _ in $(seq 1 30); do
    if curl -sf -o /dev/null http://127.0.0.1:9200; then READY=1; break; fi
    sleep 2
  done
  if [ "$READY" = 1 ]; then
    echo "     ES 就绪: http://127.0.0.1:9200"
  else
    echo "[警告] ES 60 秒内未就绪，长期记忆将自动降级 SQLite FTS5（不影响启动）"
  fi
else
  echo "[1/4] Elasticsearch: 跳过（--no-es 或 Docker 不可用；长期记忆自动降级 SQLite FTS5）"
fi

# ---------- 启动后端 / 前端 ----------
cleanup() {
  echo
  echo "[stop] 停止后端(:$API_PORT) / 前端(:$WEB_PORT)…"
  if [ -n "${API_PID:-}" ]; then kill "$API_PID" 2>/dev/null || true; fi
  if [ -n "${WEB_PID:-}" ]; then kill "$WEB_PID" 2>/dev/null || true; fi
  wait 2>/dev/null || true
  exit 0
}
trap cleanup INT TERM

echo "[2/4] FastAPI 后端:  http://127.0.0.1:$API_PORT  （日志 logs/api.log）"
( cd "$ROOT" && PYTHONPATH="$ROOT/backend" "$PY" -m uvicorn app.main:app --reload --port "$API_PORT" >"$LOGS/api.log" 2>&1 ) &
API_PID=$!

if [ "$PROD" = 1 ]; then
  echo "[3/4] Next.js 前端（生产模式）: http://127.0.0.1:$WEB_PORT  （日志 logs/web.log）"
  ( cd "$ROOT/web" && npm run build && npm run start >"$LOGS/web.log" 2>&1 ) &
else
  echo "[3/4] Next.js 前端（dev）: http://127.0.0.1:$WEB_PORT  （日志 logs/web.log）"
  ( cd "$ROOT/web" && npm run dev >"$LOGS/web.log" 2>&1 ) &
fi
WEB_PID=$!

echo
echo "[4/4] 全部服务启动中。访问 http://127.0.0.1:$WEB_PORT"
echo "      查看日志: tail -F logs/api.log logs/web.log"
echo "      按 Ctrl+C 停止全部服务"
tail -n +1 -F "$LOGS/api.log" "$LOGS/web.log"
