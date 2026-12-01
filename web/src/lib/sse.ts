import { getToken } from "./auth";
import type { ChatRequest } from "./types";

const API_BASE = "/api/v1";

export type StreamHandlers = {
  onMeta?: (data: any) => void;
  onTrace?: (data: any) => void;
  onPlan?: (data: any) => void;
  onTool?: (data: any) => void;
  onToken?: (delta: string) => void;
  onReferences?: (data: any) => void;
  onDone?: (data: any) => void;
  onError?: (data: any) => void;
};

/** 逐帧解析 SSE（event: x / data: {...} / 空行分隔），支持 POST body。 */
export async function streamChat(
  body: ChatRequest,
  handlers: StreamHandlers,
  signal?: AbortSignal,
): Promise<void> {
  const headers: Record<string, string> = { "Content-Type": "application/json", Accept: "text/event-stream" };
  const token = getToken();
  if (token) headers.Authorization = `Bearer ${token}`;

  const res = await fetch(`${API_BASE}/chat/stream`, {
    method: "POST",
    headers,
    body: JSON.stringify(body),
    signal,
  });
  if (!res.ok || !res.body) {
    throw new Error(`HTTP ${res.status}: ${await res.text().catch(() => "")}`);
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    let boundary = buffer.indexOf("\n\n");
    while (boundary >= 0) {
      const raw = buffer.slice(0, boundary);
      buffer = buffer.slice(boundary + 2);
      boundary = buffer.indexOf("\n\n");
      if (!raw.trim() || raw.startsWith(":")) continue; // 心跳帧

      let event = "message";
      const dataLines: string[] = [];
      for (const line of raw.split("\n")) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
      }
      if (!dataLines.length) continue;
      let data: any = dataLines.join("\n");
      try { data = JSON.parse(data); } catch { /* 保留字符串 */ }

      switch (event) {
        case "meta": handlers.onMeta?.(data); break;
        case "trace": handlers.onTrace?.(data); break;
        case "plan": handlers.onPlan?.(data); break;
        case "tool": handlers.onTool?.(data); break;
        case "token": handlers.onToken?.(data?.delta ?? ""); break;
        case "references": handlers.onReferences?.(data); break;
        case "done": handlers.onDone?.(data); break;
        case "error": handlers.onError?.(data); break;
      }
    }
  }
}
