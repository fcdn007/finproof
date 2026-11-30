"use client";

import { useEffect, useState } from "react";
import type { ToolItem, TraceItem } from "@/lib/types";
import { ChevronIcon, WrenchIcon } from "./Icons";

type Props = {
  trace: TraceItem[];
  tools: ToolItem[];
  running?: boolean;
  findings?: { goal: string; answer: string }[];
};

/** 运行中自增的秒数，让「深思熟虑」的长任务看起来在动而不是卡死。 */
function useTicker(active: boolean) {
  const [sec, setSec] = useState(0);
  useEffect(() => {
    if (!active) return;
    const started = Date.now();
    const id = setInterval(() => setSec(Math.round((Date.now() - started) / 1000)), 1000);
    return () => clearInterval(id);
  }, [active]);
  return sec;
}

export function TracePanel({ trace, tools, running, findings }: Props) {
  const [open, setOpen] = useState(!!running);
  const [openFinding, setOpenFinding] = useState<number | null>(null);
  const tick = useTicker(!!running);

  // 长任务一开始就展开，用户能看到每一步；跑完保持当时的展开状态。
  useEffect(() => {
    if (running) setOpen(true);
  }, [running]);
  if (!trace.length && !tools.length) return null;

  const failed = tools.filter((t) => t.error).length;
  const activeTool = tools.length > 0 && tools[tools.length - 1].status === "start" ? tools[tools.length - 1] : null;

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
        {running && (
          <span className="ml-auto inline-flex items-center gap-1.5 font-mono text-[10.5px] text-teal-300/85">
            <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-teal-300" />
            {activeTool ? `${activeTool.name} · ${tick}s` : `运行中 ${tick}s`}
          </span>
        )}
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
                  <span className="ml-2 inline-flex items-center gap-1 text-[10.5px] text-teal-300/70">
                    <span className="h-1 w-1 animate-pulse rounded-full bg-teal-300" />
                    调用中
                  </span>
                )}
              </li>
            ))}
          </ol>

          {findings && findings.length > 0 && (
            <div className="mt-3 border-t border-white/[0.06] pt-2.5">
              <p className="mb-1.5 text-[11px] uppercase tracking-[0.12em] text-slate-600">子任务结论</p>
              <ul className="space-y-1">
                {findings.map((f, i) => (
                  <li key={i} className="rounded-lg bg-white/[0.02] px-2.5 py-1.5">
                    <button
                      onClick={() => setOpenFinding(openFinding === i ? null : i)}
                      className="flex w-full items-start gap-2 text-left text-[11.5px] text-slate-400 transition hover:text-slate-200"
                    >
                      <ChevronIcon size={10} className={"mt-1 shrink-0 transition-transform " + (openFinding === i ? "rotate-90" : "")} />
                      <span className="flex-1">{f.goal}</span>
                    </button>
                    {openFinding === i && (
                      <p className="mt-1.5 max-h-64 overflow-y-auto whitespace-pre-wrap pl-4 text-[11.5px] leading-relaxed text-slate-500">
                        {f.answer}
                      </p>
                    )}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
