"use client";

import { useEffect, useState } from "react";
import { Answer } from "@/components/Answer";
import { Rail } from "@/components/Rail";
import { BookIcon, ChevronIcon, LayersIcon, SparkIcon, WrenchIcon } from "@/components/Icons";

type Company = { company: string; chunks: number; pages: number };
type Skill = { name: string; title: string; description: string; steps: number; created_at?: number };
type Report = { name: string; size: number };

type Tab = "overview" | "skills" | "eval";

export default function KnowledgeBasePage() {
  const [tab, setTab] = useState<Tab>("overview");
  const [stats, setStats] = useState<any>(null);
  const [skills, setSkills] = useState<Skill[]>([]);
  const [reports, setReports] = useState<Report[]>([]);
  const [active, setActive] = useState<string>("");
  const [markdown, setMarkdown] = useState<string>("");
  const [error, setError] = useState<string>("");

  useEffect(() => {
    (async () => {
      try {
        const [s, k, r] = await Promise.all([
          fetch("/api/v1/kb/stats").then((x) => x.json()),
          fetch("/api/v1/kb/skills").then((x) => x.json()),
          fetch("/api/v1/eval/reports").then((x) => x.json()),
        ]);
        setStats(s);
        setSkills(k.skills || []);
        setReports(r.reports || []);
      } catch (e: any) {
        setError(String(e?.message || e));
      }
    })();
  }, []);

  async function openReport(name: string) {
    setActive(name);
    setMarkdown("加载中…");
    const res = await fetch(`/api/v1/eval/reports/${name}`);
    const data = await res.json();
    setMarkdown(data.markdown || "");
  }

  const totalChunks = (stats?.companies || []).reduce((a: number, c: Company) => a + c.chunks, 0);

  return (
    <div className="min-h-dvh">
      <header className="sticky top-0 z-20 border-b border-white/[0.06] bg-[#070a0f]/70 backdrop-blur-xl">
        <div className="mx-auto flex h-14 max-w-6xl items-center gap-4 px-4 sm:px-6">
          <div className="flex items-center gap-2.5">
            <div className="flex h-7 w-7 items-center justify-center rounded-lg bg-gradient-to-br from-teal-300 to-sky-400 text-[13px] font-bold text-[#04121a]">R</div>
            <div className="text-[14px] font-semibold tracking-[0.01em] text-white">知识库</div>
          </div>
          <div className="mx-1 h-5 w-px bg-white/10" />
          <Rail />
        </div>
      </header>

      <main className="mx-auto max-w-6xl px-4 py-6 sm:px-6">
        {error && (
          <div className="mb-4 rounded-xl border border-rose-400/25 bg-rose-400/[0.06] px-3.5 py-2.5 text-[12.5px] text-rose-200">
            {error}
          </div>
        )}

        <div className="mb-5 inline-flex gap-1 rounded-full border border-white/[0.07] bg-white/[0.03] p-1">
          {([["overview", "概览", LayersIcon], ["skills", "方法库", SparkIcon], ["eval", "评估报告", BookIcon]] as const).map(
            ([key, label, Icon]) => (
              <button
                key={key}
                onClick={() => setTab(key)}
                className={
                  "flex items-center gap-1.5 rounded-full px-3.5 py-1.5 text-[12.5px] transition " +
                  (tab === key ? "bg-white/[0.09] text-white ring-1 ring-white/10" : "text-slate-400 hover:text-slate-200")
                }
              >
                <Icon size={12} className={tab === key ? "text-teal-300" : "text-slate-500"} />
                {label}
              </button>
            ),
          )}
        </div>

        {tab === "overview" && (
          <div className="space-y-5">
            <div className="grid gap-3 sm:grid-cols-3">
              <Stat label="公司" value={stats?.companies?.length ?? "—"} sub="按公司独立索引" />
              <Stat label="分块" value={totalChunks || "—"} sub={`${stats?.reports_markdown ?? "—"} 份报告 markdown`} />
              <Stat
                label="索引库"
                value={stats ? `${stats.vector_dbs?.length ?? 0} / ${stats.bm25_dbs?.length ?? 0}` : "—"}
                sub="向量库 / BM25 库"
              />
            </div>

            <div className="surface overflow-hidden rounded-2xl">
              <div className="flex items-center gap-2 border-b border-white/[0.06] px-4 py-2.5 text-[11px] uppercase tracking-wider text-slate-500">
                <BookIcon size={12} /> 公司索引
              </div>
              <table className="w-full text-[13px]">
                <thead>
                  <tr className="text-left text-[11px] text-slate-600">
                    <th className="px-4 py-2 font-normal">公司</th>
                    <th className="px-4 py-2 font-normal">分块</th>
                    <th className="px-4 py-2 font-normal">父页面</th>
                  </tr>
                </thead>
                <tbody>
                  {(stats?.companies || []).map((c: Company) => (
                    <tr key={c.company} className="border-t border-white/[0.05] hover:bg-white/[0.02]">
                      <td className="px-4 py-2.5 text-slate-200">{c.company}</td>
                      <td className="px-4 py-2.5 font-mono text-[12.5px] text-slate-400">{c.chunks}</td>
                      <td className="px-4 py-2.5 font-mono text-[12.5px] text-slate-400">{c.pages}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}

        {tab === "skills" && (
          <div className="grid gap-3 md:grid-cols-2">
            {skills.length === 0 && (
              <div className="surface col-span-full rounded-2xl px-4 py-8 text-center text-[13px] text-slate-500">
                还没有沉淀的方法。用 <code className="rounded bg-white/[0.07] px-1.5 py-0.5 text-[12px] text-teal-200">python main.py skill distill &lt;session&gt;</code> 生成。
              </div>
            )}
            {skills.map((s) => (
              <div key={s.name} className="surface group rounded-2xl p-4 transition hover:border-white/20 hover:bg-white/[0.055]">
                <div className="flex items-start justify-between gap-3">
                  <div className="text-[14px] font-medium text-slate-100">{s.title || s.name}</div>
                  <span className="shrink-0 rounded-full border border-teal-300/25 bg-teal-300/[0.08] px-2 py-0.5 text-[10.5px] text-teal-200">
                    {s.steps} 步
                  </span>
                </div>
                <p className="mt-2 text-[12.5px] leading-relaxed text-slate-400">{s.description}</p>
                <div className="mt-3 flex items-center gap-2 border-t border-white/[0.05] pt-2.5 text-[10.5px] text-slate-600">
                  <WrenchIcon size={10} />
                  <span className="font-mono">{s.name}</span>
                  {s.created_at && <span className="ml-auto">{new Date(s.created_at * 1000).toLocaleDateString("zh-CN")}</span>}
                </div>
              </div>
            ))}
          </div>
        )}

        {tab === "eval" && (
          <div className="grid gap-4 md:grid-cols-[240px_1fr]">
            <div className="surface max-h-[70vh] overflow-y-auto rounded-2xl p-1.5">
              {reports.map((r) => (
                <button
                  key={r.name}
                  onClick={() => openReport(r.name)}
                  className={
                    "flex w-full items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-left text-[11.5px] transition " +
                    (active === r.name ? "bg-white/[0.08] text-slate-100" : "text-slate-500 hover:bg-white/[0.04] hover:text-slate-300")
                  }
                >
                  <ChevronIcon size={10} className={active === r.name ? "text-teal-300" : "text-slate-700"} />
                  <span className="truncate font-mono">{r.name}</span>
                </button>
              ))}
            </div>
            <div className="surface max-h-[70vh] overflow-y-auto rounded-2xl p-5">
              {markdown ? <Answer text={markdown} references={[]} /> : (
                <div className="py-16 text-center text-[12.5px] text-slate-600">选择左侧报告查看内容</div>
              )}
            </div>
          </div>
        )}
      </main>
    </div>
  );
}

function Stat({ label, value, sub }: { label: string; value: string | number; sub?: string }) {
  return (
    <div className="surface rounded-2xl px-4 py-3.5">
      <div className="text-[10.5px] uppercase tracking-wider text-slate-600">{label}</div>
      <div className="mt-1 text-[26px] font-semibold leading-none tracking-[0.01em] accent-text">{value}</div>
      {sub && <div className="mt-1.5 text-[11px] text-slate-600">{sub}</div>}
    </div>
  );
}
