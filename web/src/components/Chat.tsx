"use client";

import { useEffect, useRef, useState } from "react";
import { streamChat } from "@/lib/sse";
import type { AssistantTurn, Mode, Reference, ToolItem, TraceItem } from "@/lib/types";
import { Answer } from "./Answer";
import { TracePanel } from "./Trace";

const MODES: { value: Mode; label: string; hint: string }[] = [
  { value: "auto", label: "自动路由", hint: "协调层判断反应式/深思熟虑" },
  { value: "reactive", label: "反应式", hint: "单步工具循环，最快" },
  { value: "deliberative", label: "深思熟虑", hint: "拆子任务多步取证，慢但全面" },
  { value: "rag", label: "固定 RAG", hint: "原流水线，结构化作答" },
];

export function Chat() {
  const [turns, setTurns] = useState<AssistantTurn[]>([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [mode, setMode] = useState<Mode>("auto");
  const [sessionId, setSessionId] = useState("web");
  const [maxTurns, setMaxTurns] = useState(8);
  const abortRef = useRef<AbortController | null>(null);
  const bottomRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [turns]);

  const patch = (id: string, fn: (t: AssistantTurn) => AssistantTurn) =>
    setTurns((prev) => prev.map((t) => (t.id === id ? fn(t) : t)));

  async function send() {
    const question = input.trim();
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
              trace: d.trace?.length ? d.trace : t.trace,
              memory: d.memory ?? t.memory,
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
      patch(id, (t) => ({ ...t, streaming: false, error: String(err?.message || err) }));
    } finally {
      setBusy(false);
      abortRef.current = null;
      patch(id, (t) => ({ ...t, streaming: false }));
    }
  }

  return (
    <div className="flex h-screen">
      <aside className="hidden w-64 shrink-0 flex-col gap-4 border-r border-ink-600 bg-ink-800/40 p-4 lg:flex">
        <div>
          <div className="text-lg font-semibold tracking-tight">RAG-cy</div>
          <div className="mt-0.5 text-xs text-slate-500">财报智能问答 · 三层混合智能体</div>
        </div>

        <label className="text-xs text-slate-400">
          处理模式
          <select
            value={mode}
            onChange={(e) => setMode(e.target.value as Mode)}
            className="mt-1 w-full rounded-md border border-ink-600 bg-ink-900 px-2 py-1.5 text-sm text-slate-200"
          >
            {MODES.map((m) => (
              <option key={m.value} value={m.value}>{m.label} — {m.hint}</option>
            ))}
          </select>
        </label>

        <label className="text-xs text-slate-400">
          会话 ID（决定记忆隔离）
          <input
            value={sessionId}
            onChange={(e) => setSessionId(e.target.value)}
            className="mt-1 w-full rounded-md border border-ink-600 bg-ink-900 px-2 py-1.5 text-sm"
          />
        </label>

        <label className="text-xs text-slate-400">
          短期记忆窗口：{maxTurns} 轮
          <input
            type="range" min={2} max={20} value={maxTurns}
            onChange={(e) => setMaxTurns(Number(e.target.value))}
            className="mt-1 w-full accent-accent"
          />
        </label>

        <button
          onClick={() => { setTurns([]); }}
          className="mt-auto rounded-md border border-ink-600 px-3 py-2 text-xs text-slate-400 hover:border-rose-500/60 hover:text-rose-300"
        >
          清空当前对话
        </button>
      </aside>

      <main className="flex min-w-0 flex-1 flex-col">
        <header className="flex items-center justify-between border-b border-ink-600 px-6 py-3">
          <div className="text-sm text-slate-400">
            会话 <span className="text-slate-200">{sessionId}</span> · 模式{" "}
            <span className="text-accent">{MODES.find((m) => m.value === mode)?.label}</span>
          </div>
          {busy && (
            <button
              onClick={() => abortRef.current?.abort()}
              className="rounded-md border border-rose-500/50 px-3 py-1 text-xs text-rose-300"
            >
              停止生成
            </button>
          )}
        </header>

        <div className="flex-1 overflow-y-auto px-6 py-6">
          <div className="mx-auto max-w-3xl space-y-6">
            {turns.length === 0 && (
              <div className="mt-24 text-center text-slate-500">
                <div className="text-base text-slate-300">问点什么，比如</div>
                <div className="mt-3 space-y-1 text-sm">
                  <div>中芯国际 2024 年营业收入是多少？</div>
                  <div>分析 2024 年盈利能力变化及原因，并结合产能利用率说明</div>
                </div>
              </div>
            )}

            {turns.map((t) => (
              <div key={t.id} className="space-y-3">
                <div className="flex justify-end">
                  <div className="max-w-[80%] rounded-2xl rounded-br-sm bg-accent-soft px-4 py-2 text-[15px] text-white">
                    {t.question}
                  </div>
                </div>
                <div className="rounded-2xl rounded-bl-sm border border-ink-600 bg-ink-800/50 px-4 py-3">
                  {t.error ? (
                    <div className="text-sm text-rose-300">出错：{t.error}</div>
                  ) : (
                    <>
                      <Answer text={t.answer} references={t.references} />
                      {t.streaming && <span className="ml-0.5 inline-block h-4 w-2 animate-pulse bg-accent align-middle" />}
                      <TracePanel trace={t.trace} tools={t.tools} />
                      <div className="mt-2 flex flex-wrap gap-3 text-[11px] text-slate-500">
                        {t.processingMode && <span>链路 {t.processingMode}</span>}
                        {t.queryType && <span>题型 {t.queryType}</span>}
                        {t.elapsed !== undefined && <span>{t.elapsed}s</span>}
                        {t.model && <span>{t.model}</span>}
                        {t.memory && typeof t.memory.tokens_saved === "number" && (
                          <span>记忆省 {t.memory.tokens_saved} tokens</span>
                        )}
                      </div>
                    </>
                  )}
                </div>
              </div>
            ))}
            <div ref={bottomRef} />
          </div>
        </div>

        <div className="border-t border-ink-600 px-6 py-4">
          <div className="mx-auto flex max-w-3xl items-end gap-3">
            <textarea
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); }
              }}
              rows={2}
              placeholder="输入问题，Enter 发送，Shift+Enter 换行"
              className="min-h-[52px] flex-1 resize-none rounded-xl border border-ink-600 bg-ink-800 px-4 py-3 text-[15px] outline-none focus:border-accent"
            />
            <button
              onClick={send}
              disabled={busy || !input.trim()}
              className="h-[52px] rounded-xl bg-accent px-5 text-sm font-medium text-ink-900 disabled:opacity-40"
            >
              {busy ? "生成中" : "发送"}
            </button>
          </div>
        </div>
      </main>
    </div>
  );
}
