# finproof Web（Next.js 15 + Tailwind）

```bash
npm install --cache ../.npm-cache     # 沙箱里 ~/.npm 只读，cache 指到仓库内
npm run dev                            # http://localhost:3000
npm run build && npm start             # 生产构建
```

- 后端默认 `http://127.0.0.1:8000`，由 `next.config.ts` 的 `API_BASE` 重写 `/api/*`。
- 页面：`/` 对话（SSE 流式，带轨迹/工具/引用），`/kb` 知识库面板（统计、方法库、评估报告）。
- 流式解析在 `src/lib/sse.ts`：手写 SSE 帧解析（`event:` / `data:` / 空行），跳过 `:` 心跳。
