"use client";

import { useEffect, useState } from "react";
import { Nav } from "@/components/Nav";

type Company = { company: string; chunks: number; pages: number };
type Skill = { name: string; title: string; description: string; steps: number; created_at?: number };
type Report = { name: string; size: number };

export default function KnowledgeBasePage() {
  const [tab, setTab] = useState<"overview" | "skills" | "eval">("overview");
  const [stats, setStats] = useState<any>(null);
  const [skills, setSkills] = useState<Skill[]>([]);
  const [reports, setReports] = useState<Report[]>([]);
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
    const res = await fetch(`/api/v1/eval/reports/${name}`);
    const data = await res.json();
    setMarkdown(data.markdown || "");
    setTab("eval");
  }

  return (
    <div className="min-h-screen">
      <header className="flex items-center justify-between border-b border-ink-600 px-6 py-3">
        <div className="flex items-center gap-4">
          <div className="text-sm font-semibold">RAG-cy · 知识库</div>
          <Nav />
        </div>
      </header>

      <main className="mx-auto max-w-5xl px-6 py-6">
        {error && <div className="mb-4 rounded-lg border border-rose-500/40 px-3 py-2 text-sm text-rose-300">{error}</div>}

        <div className="mb-5 flex gap-1 rounded-lg border border-ink-600 bg-ink-800/60 p-1 text-xs">
          {([["overview", "概览"], ["skills", "方法库"], ["eval", "评估报告"]] as const).map(([k, label]) => (
            <button
              key={k}
              onClick={() => setTab(k)}
              className={"rounded-md px-3 py-1.5 " + (tab === k ? "bg-accent text-ink-900 font-medium" : "text-slate-400")}
            >
              {label}
            </button>
          ))}
        </div>

        {tab === "overview" && (
          <div className="space-y-4">
            <div className="grid gap-4 sm:grid-cols-3">
              <Card label="公司" value={stats?.companies?.length ?? "—"} />
              <Card label="报告（markdown）" value={stats?.reports_markdown ?? "—"} />
              <Card label="向量库 / BM25 库" value={`${stats?.vector_dbs?.length ?? "—"} / ${stats?.bm25_dbs?.length ?? "—"}`} />
            </div>
            <div className="overflow-hidden rounded-xl border border-ink-600">
              <table className="w-full text-sm">
                <thead className="bg-ink-800 text-left text-xs text-slate-400">
                  <tr><th className="px-4 py-2">公司</th><th className="px-4 py-2">分块</th><th className="px-4 py-2">父页面</th></tr>
                </thead>
                <tbody>
                  {(stats?.companies || []).map((c: Company) => (
                    <tr key={c.company} className="border-t border-ink-600">
                      <td className="px-4 py-2">{c.company}</td>
                      <td className="px-4 py-2 text-slate-300">{c.chunks}</td>
                      <td className="px-4 py-2 text-slate-300">{c.pages}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}

        {tab === "skills" && (
          <div className="space-y-3">
            {skills.length === 0 && <div className="text-sm text-slate-500">还没有沉淀的方法，用 `python main.py skill distill &lt;session&gt;` 生成。</div>}
            {skills.map((s) => (
              <div key={s.name} className="rounded-xl border border-ink-600 bg-ink-800/40 px-4 py-3">
                <div className="text-sm font-medium text-slate-100">{s.title || s.name}</div>
                <div className="mt-1 text-xs text-slate-400">{s.description}</div>
                <div className="mt-2 flex gap-3 text-[11px] text-slate-500">
                  <span>{s.name}</span><span>{s.steps} 步</span>
                  {s.created_at && <span>{new Date(s.created_at * 1000).toLocaleString("zh-CN")}</span>}
                </div>
              </div>
            ))}
          </div>
        )}

        {tab === "eval" && (
          <div className="grid gap-4 md:grid-cols-[260px_1fr]">
            <div className="space-y-1">
              {reports.map((r) => (
                <button key={r.name} onClick={() => openReport(r.name)}
                  className="block w-full truncate rounded-md px-2 py-1.5 text-left text-xs text-slate-400 hover:bg-ink-800 hover:text-slate-200">
                  {r.name}
                </button>
              ))}
            </div>
            <pre className="max-h-[70vh] overflow-auto whitespace-pre-wrap rounded-xl border border-ink-600 bg-ink-800/40 p-4 text-xs text-slate-300">
              {markdown || "选择左侧报告查看内容"}
            </pre>
          </div>
        )}
      </main>
    </div>
  );
}

function Card({ label, value }: { label: string; value: string | number }) {
  return (
    <div className="rounded-xl border border-ink-600 bg-ink-800/40 px-4 py-3">
      <div className="text-xs text-slate-500">{label}</div>
      <div className="mt-1 text-xl font-semibold text-slate-100">{value}</div>
    </div>
  );
}
