# Web 架构：FastAPI 后端 + Next.js 前端 + SSE 流式

> 面向：要部署 / 二次开发 Web 界面的开发者
> 覆盖：`backend/`（FastAPI）、`web/`（Next.js 15）、SSE 事件协议、启动方式、生产注意事项
> 最后更新：2026-11-30

## 0. 一句话定位

把原先「Streamlit 单文件界面 + 同步调用」拆成 **HTTP API + 独立前端**：内核（`finproof/`）仍是同一套 Python 代码，
后端把它的**同步生成器**桥接成 **SSE 事件流**，前端逐帧渲染「回答正文 + 工具调用 + 编排轨迹 + 引用」。

```
浏览器 (Next.js :3000)
   │  POST /api/v1/chat/stream   (fetch + ReadableStream)
   ▼
Next rewrite ──► FastAPI :8000
                    │  asyncio.Queue
                    ▼
             工作线程 (threading)
                    │  同步生成器
                    ▼
        agent/graph.py  HybridAgent.run_stream
              ├─ assess（协调层，判 reactive / deliberative）
              ├─ reactive  → FinancialAgent.run_stream（openai stream + tools）
              └─ deliberative → plan → 子任务取证 → stream_chat 汇总
                    │
                    ▼
        qa / retrieval / memory / es（复用 finproof/ 全部能力）
```

## 1. 目录

```
backend/
  pyproject.toml
  app/
    main.py                  # create_app：CORS + 路由挂载（/api/v1）
    core/config.py           # pydantic-settings，读仓库根 .env（含 JWT 配置）
    core/security.py         # JWT 签发/校验 + bcrypt 密码哈希
    api/deps.py              # Pipeline / MemoryManager 单例 + get_current_user / require_admin
    api/routes/v1/
      health.py              # /health、/health/ready
      auth.py                # POST /auth/register、/auth/login、GET /auth/me
      users.py               # GET/POST /users、PATCH /users/{id}（管理员）
      chat.py                # POST /chat/stream（SSE）、POST /chat（聚合）
      kb.py                  # /kb/stats、/kb/skills、/kb/health/reports、/kb/versions
      evaluation.py          # /eval/sets、/eval/reports、/eval/run
    schemas/chat.py          # ChatRequest / ChatResponse
    schemas/auth.py          # LoginRequest / RegisterRequest / UserRead / TokenResponse
    services/chat_service.py # 同步生成器 → 线程 → asyncio.Queue → 心跳
    services/user_store.py   # SQLite 用户存储（首个注册用户自动 admin）
    streaming/sse.py         # SSE 编码（event/data、X-Accel-Buffering: no）
web/
  src/app/{page.tsx,kb/page.tsx,layout.tsx,globals.css}
  src/components/{Chat,Answer,Trace,Rail,AuthGate,EmptyState,Icons}.tsx
  src/lib/{sse.ts,types.ts,auth.ts}
```

## 2. SSE 事件协议

一行 `event: <type>` + 若干 `data: <json>`，空行分隔；`: ping` 为心跳（浏览器不派发）。

| event | 触发点 | data 关键字段 |
|---|---|---|
| `meta` | 连接建立 / 协调层判定完成 | `session_id`、`mode`、`model`；`processing_mode`、`query_type`、`reason` |
| `trace` | 每个编排节点 | `node`、`label`、`seconds`、`steps` |
| `plan` | 深思熟虑拆完子任务 | `subtasks: string[]` |
| `tool` | 工具调用开始/结束 | `name`、`args`、`status`、`seconds`、`error` |
| `token` | 模型逐字输出 | `delta` |
| `references` | RAG 模式收尾 | `items: [{pdf_sha1, page_index, file_name}]` |
| `done` | 一轮结束 | `final_answer`、`steps`、`trace`、`memory`、`processing_mode`、`elapsed` |
| `error` | 流内异常 | `code`、`message` |

约定：`done` 一定在最后；`error` 之后连接关闭；心跳默认 15 秒（`SSE_HEARTBEAT_SECONDS`）。

## 3. 启动

```bash
# 一键启动（推荐）：ES（可选）→ 后端 :8000 → 前端 :3000，日志写 logs/
./start-all.sh            # Linux/macOS；Windows 用 .\start-all.ps1
./start-all.sh --setup    # 首次：重建 .venv + pip install -r requirements.txt + npm install
./start-all.sh --no-es    # 已有 ES 在跑时跳过容器检查
./start-all.sh --prod     # 前端 npm run build && npm start

# 手动启动（仓库根目录）
.venv/bin/python -m pip install -r requirements.txt          # 已含 fastapi
cd backend && PYTHONPATH=. ../.venv/bin/python -m uvicorn app.main:app --reload --port 8000

# 前端
cd web && npm install && npm run dev   # http://localhost:3000
```

前端把 `/api/*` 重写到 `http://127.0.0.1:8000/api/*`（`web/next.config.ts` 的 `API_BASE` 可覆盖）。

## 4. 配置（仓库根 `.env`）

| 变量 | 作用 | 默认 |
|---|---|---|
| `SECRET_KEY` | JWT 签名密钥；**生产必须覆盖** | `finproof-dev-secret-key-change-me-in-prod` |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | JWT 有效期（分钟） | `10080`（7 天） |
| `API_TOKEN` | 遗留单用户鉴权（兼容旧 `require_token` 路径）；配置了才校验 | 空 |
| `DEFAULT_MODE` | 前端默认模式（前端仅作初值，界面上的「自动 / 手动」开关优先） | `auto` |
| `DEFAULT_MODEL` | 覆盖推理模型 | `qwen-plus` |
| `MEMORY_BACKEND` | `auto / es / sqlite` | `auto` |
| `SSE_HEARTBEAT_SECONDS` | 心跳间隔 | `15` |
| `CORS_ORIGINS` | 允许的前端来源（JSON 数组） | localhost:3000 |

> JWT 多用户：`POST /api/v1/auth/register` 注册（**首个注册用户自动成为管理员**）、`POST /api/v1/auth/login` 登录；
> 用户数据存在 `data/stock_data/auth/users.db`（SQLite）。前端 `AuthGate` 挂载时用 `GET /api/v1/auth/me` 校验登录态，
> `web/src/lib/auth.ts` 统一在请求头带 `Authorization: Bearer <token>`，401 自动清登录态。管理员接口在 `/api/v1/users`。

## 5. 生产注意

1. **反向代理必须关闭缓冲**：`proxy_buffering off;` + 透传 `X-Accel-Buffering: no`（后端已带该头）。
2. 深思熟虑一轮可达 2–6 分钟，`proxy_read_timeout` 建议 ≥ 600s。
3. 内核是同步阻塞的，FastAPI 只做单进程 + 线程池；**并发 > 2 时应起多 worker 或加队列**（索引只读，多 worker 安全）。
4. `--reload` 只用于开发：热重载会重建 Pipeline（约 1–2 秒）。
5. 前端 `npm run build` 后可用 `npm start`；静态产物不含数据，数据全部走 API。

## 6. 与历史 Streamlit 的关系

`app_streamlit.py` 已删除。本项目是前后端分离项目：界面统一由 `web/`（Next.js 对话页 + `/kb` 知识库页）承担，
后端仅暴露 HTTP API（`backend/app/api/routes/v1/`）。

## 模式选择：自动 / 手动

界面把处理模式收敛成一个二选一开关：

- **自动**（默认）：前端发送 `mode=auto`，由协调层（`assess` 节点）按问题类型在 `reactive`（单指标、口径解释、库元信息）与 `deliberative`（跨报告核对、归因、趋势、投资判断）之间选择，并在 `trace` 事件里给出理由。
- **手动**：用户指定 `reactive` / `deliberative` / `rag` 之一，此时 `mode` 直接传给后端，**协调层跳过判定**（`assess` 秒过），适合需要确定耗时或固定行为的场景。

两种情况下，`meta` 事件都会回传后端实际使用的 `processing_mode`，前端在回答下方展示。


## 排版约定（中文）

- 全局 `letter-spacing: 0.03em`，Markdown 正文 `.prose-fin` 同为 `0.03em` + `line-height: 1.88`——中文密排容易发闷，加千分之三的字距即可，拉丁字符几乎无感。
- 标题不再用负字距（`tracking-tight` 已改为 `tracking-[0.01em]`），中文标题负字距会显得挤。
- 生产部署建议 `npm run build && npm run start`（`next start`），dev 模式在被 `next build` 覆盖 `.next` 后会丢静态资源（CSS 404、页面裸奔）。

## 长任务的进度反馈

深思熟虑模式一轮可能跑 5–7 分钟。为了让用户知道没卡死：
- 后端把每个子任务 ReAct 循环里的 `tool` 事件实时透出（带 `subtask` 序号），`done` 额外带 `findings`（各子任务结论）。
- 前端轨迹面板头部在 `streaming` 期间显示「工具名 · Ns」并每秒自增；展开后可以看到 `plan` / `execute[i]` / 工具调用 / `synthesize` 的全过程，底部「子任务结论」可逐条展开原文。
