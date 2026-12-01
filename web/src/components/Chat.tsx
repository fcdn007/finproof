"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { clearSession, getStoredUser } from "@/lib/auth";
import { streamChat } from "@/lib/sse";
import type { AssistantTurn, Mode, Reference, ToolItem, TraceItem } from "@/lib/types";
import { Answer } from "./Answer";
import { EmptyState } from "./EmptyState";
import { TracePanel } from "./Trace";
import { Rail } from "./Rail";
import { BoltIcon, BrainIcon, LayersIcon, ResetIcon, SendIcon, SparkIcon, StopIcon } from "./Icons";

/** 手动模式下可选的三种具体处理方式（auto 由协调层决定，不在这里）。 */
const MANUAL_MODES: { value: Mode; label: string; hint: string; Icon: typeof BoltIcon }[] = [
  { value: "reactive", label: "反应式", hint: "单步工具循环，最快", Icon: BoltIcon },
  { value: "deliberative", label: "深思熟虑", hint: "拆子任务多步取证，慢而全", Icon: BrainIcon },
  { value: "rag", label: "固定 RAG", hint: "原流水线，结构化作答", Icon: LayersIcon },
];

export function Chat() {
  const [turns, setTurns] = useState<AssistantTurn[]>([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [auto, setAuto] = useState(true);
  const [manualMode, setManualMode] = useState<Mode>("reactive");
  const [sessionId, setSessionId] = useState("web");
  const [maxTurns, setMaxTurns] = useState(8);
  const [healthy, setHealthy] = useState<boolean | null>(null);
  const [user] = useState(() => getStoredUser());
  const abortRef = useRef<AbortController | null>(null);
  const bottomRef = useRef<HTMLDivElement | null>(null);
  const scrollRef = useRef<HTMLDivElement | null>(null);

  const mode: Mode = auto ? "auto" : manualMode;
  const current = useMemo(
    () => (auto ? null : MANUAL_MODES.find((m) => m.value === manualMode)!),
    [auto, manualMode],
  );

  useEffect(() => {
    fetch("/api/v1/health")
      .then((r) => r.json())
      .then(() => setHealthy(true))
      .catch(() => setHealthy(false));
  }, []);

  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 220;
    if (nearBottom) bottomRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [turns]);

  /** 合并轨迹：按 node+label 去重，保留流式期间已收到的节点（done 里通常只带一部分）。 */
  const mergeTrace = (current: TraceItem[], incoming?: TraceItem[]) => {
    if (!incoming?.length) return current;
    const key = (x: TraceItem) => `${x.node || ""}|${x.label || ""}`;
    const seen = new Set(current.map(key));
    return [...current, ...incoming.filter((x) => !seen.has(key(x)))];
  };

  const patch = (id: string, fn: (t: AssistantTurn) => AssistantTurn) =>
    setTurns((prev) => prev.map((t) => (t.id === id ? fn(t) : t)));

  async function send(override?: string) {
    const question = (override ?? input).trim();
    if (!question || busy) return;
    setInput("");
    setBusy(true);

    const id = `${Date.now()}`;
    const turn: AssistantTurn = {
      id, question, answer: "", streaming: true, trace: [], tools: [], references: [],
    };
    setTurns((prev) => [...prev, turn]);

    const controller = new AbortController();
    abortRef.current = controller;

    try {
      await streamChat(
        { question, session_id: sessionId, mode, max_turns: maxTurns },
        {
          onMeta: (d) => patch(id, (t) => ({ ...t, mode: d.mode, model: d.model })),
          onTrace: (d: TraceItem) => patch(id, (t) => ({ ...t, trace: [...t.trace, d] })),
          onTool: (d: ToolItem) =>
            patch(id, (t) => {
              const tools = [...t.tools];
              const last = tools[tools.length - 1];
              if (d.status === "end" && last && last.name === d.name && last.status === "start") {
                tools[tools.length - 1] = { ...last, ...d };
              } else {
                tools.push(d);
              }
              return { ...t, tools };
            }),
          onToken: (delta) => patch(id, (t) => ({ ...t, answer: t.answer + delta })),
          onReferences: (d) => patch(id, (t) => ({ ...t, references: (d.items || []) as Reference[] })),
          onDone: (d) =>
            patch(id, (t) => ({
              ...t,
              streaming: false,
              answer: d.final_answer || t.answer,
              trace: mergeTrace(t.trace, d.trace),
              memory: d.memory ?? t.memory,
              findings: d.findings ?? t.findings,
              processingMode: d.processing_mode,
              queryType: d.query_type,
              elapsed: d.elapsed,
              model: d.model ?? t.model,
            })),
          onError: (d) => patch(id, (t) => ({ ...t, streaming: false, error: `${d.code}: ${d.message}` })),
        },
        controller.signal,
      );
    } catch (err: any) {
      if (err?.name !== "AbortError") {
        patch(id, (t) => ({ ...t, streaming: false, error: String(err?.message || err) }));
      }
    } finally {
      setBusy(false);
      abortRef.current = null;
      patch(id, (t) => ({ ...t, streaming: false }));
    }
  }

  return (
    <div className="flex h-dvh flex-col">
      {/* 顶栏 */}
      <header className="sticky top-0 z-20 border-b border-white/[0.06] bg-[#070a0f]/70 backdrop-blur-xl">
        <div className="mx-auto flex h-14 max-w-6xl items-center gap-4 px-4 sm:px-6">
          <div className="flex items-center gap-2.5">
            <div className="flex h-7 w-7 items-center justify-center rounded-lg bg-gradient-to-br from-teal-300 to-sky-400 text-[13px] font-bold text-[#04121a]">
              R
            </div>
            <div className="leading-none">
              <div className="text-[14px] font-semibold tracking-[0.01em] text-white">RAG-cy</div>
              <div className="mt-1 text-[10.5px] text-slate-500">财报智能问答</div>
            </div>
          </div>
          <div className="mx-1 h-5 w-px bg-white/10" />
          <Rail />
          <div className="ml-auto flex items-center gap-3">
            <div className="hidden items-center gap-1.5 text-[11px] text-slate-500 sm:flex">
              <span
                className={
                  "h-1.5 w-1.5 rounded-full " +
                  (healthy === null ? "bg-slate-600" : healthy ? "bg-teal-400 dot-pulse" : "bg-rose-400")
                }
              />
              {healthy === null ? "连接中" : healthy ? "API 正常" : "API 不可用"}
            </div>
            {user && (
              <div className="hidden items-center gap-2 sm:flex">
                <span className="rounded-full border border-white/[0.08] bg-white/[0.04] px-2.5 py-1 text-[11px] text-slate-300">
                  {user.full_name || user.email}
                  {user.role === "admin" && <span className="ml-1 text-teal-300">· 管理员</span>}
                </span>
                <button
                  onClick={() => { clearSession(); window.location.reload(); }}
                  className="rounded-lg border border-white/10 px-2 py-1 text-[11px] text-slate-500 transition hover:border-rose-400/40 hover:text-rose-300"
                >
                  退出
                </button>
              </div>
            )}
          </div>
        </div>
      </header>

      <div className="mx-auto flex w-full max-w-6xl flex-1 overflow-hidden">
        {/* 设置侧栏 */}
        <aside className="hidden w-60 shrink-0 flex-col gap-5 border-r border-white/[0.06] px-4 py-5 lg:flex">
          <section>
            <Label>处理模式</Label>
            <ModeSwitch auto={auto} onChange={setAuto} />
            {auto ? (
              <p className="mt-2 rounded-lg bg-white/[0.03] px-2.5 py-2 text-[10.5px] leading-relaxed text-slate-500 ring-1 ring-white/[0.05]">
                协调层分析问题类型，自动在<b className="text-slate-300">反应式</b>（快）与
                <b className="text-slate-300">深思熟虑</b>（全）之间选择。
              </p>
            ) : (
              <div className="mt-2 space-y-1">
                {MANUAL_MODES.map(({ value, label, hint, Icon }) => (
                  <button
                    key={value}
                    onClick={() => setManualMode(value)}
                    className={
                      "flex w-full items-start gap-2 rounded-lg px-2 py-1.5 text-left transition " +
                      (manualMode === value
                        ? "bg-white/[0.07] text-white ring-1 ring-white/10"
                        : "text-slate-400 hover:bg-white/[0.04] hover:text-slate-200")
                    }
                  >
                    <Icon size={13} className={"mt-[3px] " + (manualMode === value ? "text-teal-300" : "text-slate-500")} />
                    <span className="min-w-0">
                      <span className="block text-[12.5px]">{label}</span>
                      <span className="block text-[10.5px] leading-tight text-slate-500">{hint}</span>
                    </span>
                  </button>
                ))}
              </div>
            )}
          </section>

          <section>
            <Label>会话</Label>
            <input
              value={sessionId}
              onChange={(e) => setSessionId(e.target.value)}
              className="mt-2 w-full rounded-lg border border-white/10 bg-white/[0.04] px-2.5 py-1.5 text-[12.5px] text-slate-200 outline-none transition focus:border-teal-300/40 focus:bg-white/[0.06]"
            />
            <p className="mt-1.5 text-[10.5px] leading-relaxed text-slate-600">相同 ID 共享短期窗口与长期记忆</p>
          </section>

          <section>
            <Label>
              短期窗口 <span className="text-slate-600">{maxTurns} 轮</span>
            </Label>
            <input
              type="range" min={2} max={20} value={maxTurns}
              onChange={(e) => setMaxTurns(Number(e.target.value))}
              className="mt-2.5 w-full accent-teal-300"
            />
          </section>

          <button
            onClick={() => setTurns([])}
            className="mt-auto flex items-center justify-center gap-1.5 rounded-lg border border-white/10 px-2.5 py-2 text-[11.5px] text-slate-500 transition hover:border-rose-400/40 hover:text-rose-300"
          >
            <ResetIcon size={12} /> 清空对话
          </button>
        </aside>

        {/* 主区 */}
        <main className="flex min-w-0 flex-1 flex-col">
          <div ref={scrollRef} className="flex-1 overflow-y-auto px-4 py-6 sm:px-6">
            <div className="mx-auto max-w-3xl">
              {turns.length === 0 && (
                <EmptyState
                  onPick={(q) => {
                    setInput(q);
                    void send(q);
                  }}
                />
              )}

              <div className="space-y-7">
                {turns.map((t) => (
                  <div key={t.id} className="rise">
                    {/* 用户 */}
                    <div className="flex justify-end">
                      <div className="max-w-[85%] rounded-2xl rounded-br-md bg-gradient-to-br from-teal-300/90 to-sky-400/90 px-3.5 py-2 text-[14px] leading-relaxed text-[#04121a] shadow-[0_8px_24px_-14px_rgba(56,189,248,0.8)]">
                        {t.question}
                      </div>
                    </div>

                    {/* 助手 */}
                    <div className="mt-3 flex gap-3">
                      <div className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-white/[0.06] ring-1 ring-white/10">
                        <SparkIcon size={13} className="text-teal-200" />
                      </div>
                      <div className="min-w-0 flex-1">
                        {t.error ? (
                          <div className="rounded-xl border border-rose-400/25 bg-rose-400/[0.06] px-3.5 py-2.5 text-[13px] text-rose-200">
                            出错：{t.error}
                          </div>
                        ) : t.answer ? (
                          <>
                            <Answer text={t.answer} references={t.references} />
                            {t.streaming && <span className="caret" />}
                          </>
                        ) : t.streaming ? (
                          <LiveStatus turn={t} />
                        ) : (
                          <div className="space-y-2 pt-1">
                            <div className="h-3 w-40 rounded shimmer" />
                            <div className="h-3 w-64 rounded shimmer" />
                          </div>
                        )}

                        {!t.error && (
                          <TracePanel
                            trace={t.trace}
                            tools={t.tools}
                            running={t.streaming}
                            findings={t.findings}
                          />
                        )}

                        {(t.processingMode || t.elapsed !== undefined || t.memory) && (
                          <div className="mt-2 flex flex-wrap items-center gap-2 text-[10.5px] text-slate-600">
                            {t.processingMode && (
                              <span className="rounded border border-white/[0.07] px-1.5 py-0.5">{t.processingMode}</span>
                            )}
                            {t.queryType && <span className="text-slate-600">{t.queryType}</span>}
                            {t.elapsed !== undefined && <span className="font-mono">{t.elapsed}s</span>}
                            {typeof t.memory?.tokens_saved === "number" && Number(t.memory.tokens_saved) > 0 && (
                              <span className="text-teal-400/60">记忆省 {String(t.memory.tokens_saved)} tok</span>
                            )}
                          </div>
                        )}
                      </div>
                    </div>
                  </div>
                ))}
              </div>
              <div ref={bottomRef} className="h-4" />
            </div>
          </div>

          {/* 移动端设置 */}
          <details className="border-t border-white/[0.06] bg-white/[0.015] px-4 py-2 lg:hidden">
            <summary className="flex cursor-pointer list-none items-center gap-2 text-[11.5px] text-slate-500">
              <ModeBadge auto={auto} current={current} />
              <span className="text-slate-600">·</span>
              <span className="font-mono text-[10.5px]">{sessionId}</span>
              <span className="ml-auto text-slate-600">设置</span>
            </summary>
            <div className="mt-2.5 space-y-2.5">
              <ModeSwitch auto={auto} onChange={setAuto} />
              {!auto && (
                <div className="flex flex-wrap gap-1.5">
                  {MANUAL_MODES.map(({ value, label, Icon }) => (
                    <button
                      key={value}
                      onClick={() => setManualMode(value)}
                      className={
                        "flex items-center gap-1 rounded-full px-2.5 py-1 text-[11px] transition " +
                        (manualMode === value ? "bg-white/[0.09] text-white ring-1 ring-white/10" : "text-slate-500")
                      }
                    >
                      <Icon size={10} className={manualMode === value ? "text-teal-300" : "text-slate-600"} />
                      {label}
                    </button>
                  ))}
                </div>
              )}
              <div className="flex items-center gap-2">
                <input
                  value={sessionId}
                  onChange={(e) => setSessionId(e.target.value)}
                  className="flex-1 rounded-lg border border-white/10 bg-white/[0.04] px-2.5 py-1.5 text-[12px] text-slate-200 outline-none focus:border-teal-300/40"
                />
                <span className="text-[10.5px] text-slate-600">窗口 {maxTurns} 轮</span>
                <input
                  type="range" min={2} max={20} value={maxTurns}
                  onChange={(e) => setMaxTurns(Number(e.target.value))}
                  className="w-24 accent-teal-300"
                />
              </div>
            </div>
          </details>

          {/* 输入区 */}
          <div className="border-t border-white/[0.06] bg-[#070a0f]/60 px-4 py-3.5 backdrop-blur-xl sm:px-6">
            <div className="mx-auto max-w-3xl">
              <div className="surface-strong rounded-2xl p-1.5 transition focus-within:border-teal-300/30 focus-within:ring-1 focus-within:ring-teal-300/20">
                <textarea
                  value={input}
                  onChange={(e) => setInput(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                      e.preventDefault();
                      send();
                    }
                  }}
                  rows={2}
                  placeholder="问点什么…  Enter 发送，Shift + Enter 换行"
                  className="max-h-40 min-h-[46px] w-full resize-none bg-transparent px-3 py-2 text-[14px] leading-relaxed text-slate-100 outline-none placeholder:text-slate-600"
                />
                <div className="flex items-center gap-2 px-2 pb-1">
                  <span className="flex items-center gap-1 rounded-full bg-white/[0.05] px-2 py-1 text-[10.5px] text-slate-400 ring-1 ring-white/[0.06]">
                    <ModeBadge auto={auto} current={current} />
                  </span>
                  <span className="text-[10.5px] text-slate-600">{sessionId}</span>
                  <div className="ml-auto flex items-center gap-2">
                    {busy ? (
                      <button
                        onClick={() => abortRef.current?.abort()}
                        className="flex items-center gap-1.5 rounded-lg border border-rose-400/30 px-2.5 py-1.5 text-[11.5px] text-rose-300 transition hover:bg-rose-400/10"
                      >
                        <StopIcon size={11} /> 停止
                      </button>
                    ) : (
                      <button
                        onClick={() => send()}
                        disabled={!input.trim()}
                        className="accent-btn flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-[12px] font-medium transition"
                      >
                        <SendIcon size={12} /> 发送
                      </button>
                    )}
                  </div>
                </div>
              </div>
              <p className="mt-2 text-center text-[10px] text-slate-600">
                回答基于知识库检索，数值均附 PDF 页码；模型可能出错，请以原文为准
              </p>
            </div>
          </div>
        </main>
      </div>
    </div>
  );
}

function Label({ children }: { children: React.ReactNode }) {
  return (
    <div className="flex items-center justify-between text-[10.5px] font-medium uppercase tracking-wider text-slate-600">
      {children}
    </div>
  );
}

/** 自动 / 手动 二选一分段开关。 */
function ModeSwitch({ auto, onChange }: { auto: boolean; onChange: (v: boolean) => void }) {
  return (
    <div className="mt-2 grid grid-cols-2 gap-0.5 rounded-lg border border-white/[0.07] bg-white/[0.02] p-0.5">
      {[
        { v: true, label: "自动", hint: "Agent 自行决定" },
        { v: false, label: "手动", hint: "由我指定" },
      ].map(({ v, label, hint }) => (
        <button
          key={String(v)}
          onClick={() => onChange(v)}
          title={hint}
          className={
            "rounded-[7px] px-2 py-1.5 text-center text-[12px] transition " +
            (auto === v
              ? "bg-white/[0.09] text-white shadow-sm ring-1 ring-white/10"
              : "text-slate-500 hover:text-slate-300")
          }
        >
          {label}
          <span className="mt-0.5 block text-[9.5px] font-normal text-slate-600">{hint}</span>
        </button>
      ))}
    </div>
  );
}

function ModeBadge({ auto, current }: { auto: boolean; current: { label: string; Icon: typeof BoltIcon } | null }) {
  if (auto) {
    return (
      <>
        <SparkIcon size={10} className="text-teal-300" />
        自动
      </>
    );
  }
  const Icon = current?.Icon ?? BoltIcon;
  return (
    <>
      <Icon size={10} className="text-teal-300" />
      手动 · {current?.label ?? "反应式"}
    </>
  );
}


/** 深思熟虑等长任务在出正文之前，先把「正在做什么」写在一行里，避免只看到空白。 */
function LiveStatus({ turn }: { turn: AssistantTurn }) {
  const [sec, setSec] = useState(0);
  useEffect(() => {
    const started = Date.now();
    const id = setInterval(() => setSec(Math.round((Date.now() - started) / 1000)), 1000);
    return () => clearInterval(id);
  }, []);

  const lastTool = turn.tools[turn.tools.length - 1];
  const lastTrace = turn.trace[turn.trace.length - 1];
  const running = lastTool && lastTool.status === "start";
  const label = running
    ? `正在调用 ${lastTool!.name}`
    : lastTrace
    ? String(lastTrace.label).replace(/^完成：/, "")
    : "正在分析问题";

  const done = turn.trace.filter((x) => x.node?.startsWith("execute")).length;

  return (
    <div className="rounded-xl border border-white/[0.07] bg-white/[0.02] px-3 py-2.5">
      <div className="flex items-center gap-2 text-[12.5px] text-slate-300">
        <span className="relative flex h-2 w-2">
          <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-teal-300/60" />
          <span className="relative inline-flex h-2 w-2 rounded-full bg-teal-300" />
        </span>
        <span className="truncate">{label}</span>
        <span className="ml-auto shrink-0 font-mono text-[11px] text-slate-500">{sec}s</span>
      </div>
      <div className="mt-2 space-y-1.5">
        <div className="h-2.5 w-11/12 rounded shimmer" />
        <div className="h-2.5 w-2/3 rounded shimmer" />
      </div>
      {done > 0 && (
        <p className="mt-2 text-[10.5px] text-slate-600">已推进 {done} 个节点</p>
      )}
    </div>
  );
}
