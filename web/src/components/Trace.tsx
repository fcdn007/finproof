"use client";

import { useState } from "react";
import type { ToolItem, TraceItem } from "@/lib/types";

export function TracePanel({ trace, tools }: { trace: TraceItem[]; tools: ToolItem[] }) {
  const [open, setOpen] = useState(false);
  if (!trace.length && !tools.length) return null;

  return (
    <div className="mt-2 rounded-lg border border-ink-600 bg-ink-800/60">
      <button
        onClick={() => setOpen(!open)}
        className="flex w-full items-center gap-2 px-3 py-2 text-left text-xs text-slate-400 hover:text-slate-200"
      >
        <span className="text-accent">{open ? "▾" : "▸"}</span>
        执行轨迹 · {trace.length} 步 / {tools.length} 次工具调用
      </button>
      {open && (
        <div className="space-y-1 border-t border-ink-600 px-3 py-2">
          {trace.map((t, i) => (
            <div key={i} className="flex gap-2 text-xs text-slate-400">
              <span className="w-24 shrink-0 text-slate-500">{t.node}</span>
              <span className="flex-1">{t.label}</span>
              {t.seconds !== undefined && <span className="text-slate-600">{t.seconds}s</span>}
            </div>
          ))}
          {tools.map((t, i) => (
            <div key={`tool-${i}`} className={t.error ? "text-xs text-rose-400" : "text-xs text-slate-500"}>
              <span className="mr-1">⚙</span>
              {t.name}
              {t.status === "end" && t.seconds !== undefined && ` · ${t.seconds}s`}
              {t.status === "start" && " · 调用中…"}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
