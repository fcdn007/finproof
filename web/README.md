# finproof Web（Next.js 15 + Tailwind）

```bash
npm install                 # 安装依赖
npm run dev                 # http://localhost:3000
npm run build && npm start  # 生产构建
```

或从仓库根目录一键启动全部服务（ES 可选 + 后端 :8000 + 前端 :3000）：

```bash
cd .. && ./start-all.sh     # Windows: .\start-all.ps1
```

- 后端默认 `http://127.0.0.1:8000`，由 `next.config.ts` 的 `API_BASE` 重写 `/api/*`。
- **多用户 Auth（JWT）**：首次打开先注册/登录（`components/AuthGate.tsx`），首个注册账号自动成为管理员；token 存 localStorage，`lib/auth.ts` 统一注入 `Authorization: Bearer`，401 自动清登录态。
- 页面：`/` 对话（SSE 流式，带轨迹/工具/引用），`/kb` 知识库面板（统计、方法库、评估报告）。
- 流式解析在 `src/lib/sse.ts`：手写 SSE 帧解析（`event:` / `data:` / 空行），跳过 `:` 心跳。
