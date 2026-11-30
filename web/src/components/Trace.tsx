"use client";

import { useState } from "react";
import type { ToolItem, TraceItem } from "@/lib/types";
import { ChevronIcon, WrenchIcon } from "./Icons";

export function TracePanel({ trace, tools }: { trace: TraceItem[]; tools: ToolItem[] }) {
  const [open, setOpen] = useState(false);
  if (!trace.length && !tools.length) return null;

  const failed = tools.filter((t) => t.error).length;

  return (
    <div className="mt-3 overflow-hidden rounded-xl border border-white/[0.07] bg-white/[0.02]">
      <button
        onClick={() => setOpen(!open)}
        className="flex w-full items-center gap-2 px-3 py-2 text-left text-[11.5px] text-slate-500 transition hover:bg-white/[0.03] hover:text-slate-300"
      >
        <ChevronIcon size={12} className={"transition-transform " + (open ? "rotate-90" : "")} />
        <span>执行轨迹</span>
        <span className="text-slate-600">·</span>
        <span>{trace.length} 步</span>
        <span className="text-slate-600">·</span>
        <span>{tools.length} 次工具</span>
        {failed > 0 && <span className="text-rose-400/80">· {failed} 次失败</span>}
      </button>

      {open && (
        <div className="border-t border-white/[0.06] px-3 py-2.5">
          <ol className="relative space-y-2 border-l border-white/[0.08] pl-4">
            {trace.map((t, i) => (
              <li key={`t-${i}`} className="relative text-[12px] leading-relaxed">
                <span className="absolute -left-[21px] top-[6px] h-1.5 w-1.5 rounded-full bg-teal-300/70" />
                <span className="mr-2 font-mono text-[10.5px] uppercase tracking-wide text-slate-600">{t.node}</span>
                <span className="text-slate-400">{t.label}</span>
                {t.seconds !== undefined && (
                  <span className="ml-2 font-mono text-[10.5px] text-slate-600">{t.seconds}s</span>
                )}
              </li>
            ))}
            {tools.map((t, i) => (
              <li key={`w-${i}`} className="relative text-[12px] leading-relaxed">
                <span className={"absolute -left-[21px] top-[6px] h-1.5 w-1.5 rounded-full " + (t.error ? "bg-rose-400/80" : "bg-sky-300/60")} />
                <span className="inline-flex items-center gap-1 text-slate-400">
                  <WrenchIcon size={10} className="text-slate-600" />
                  <span className="font-mono text-[11px]">{t.name}</span>
                </span>
                {t.status === "end" ? (
                  <span className={"ml-2 font-mono text-[10.5px] " + (t.error ? "text-rose-400/80" : "text-slate-600")}>
                    {t.error ? "失败" : `${t.seconds ?? 0}s`}
                  </span>
                ) : (
                  <span className="ml-2 text-[10.5px] text-teal-300/70">调用中…</span>
                )}
              </li>
            ))}
          </ol>
        </div>
      )}
    </div>
  );
}
