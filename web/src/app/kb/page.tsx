"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { api, getToken } from "@/lib/auth";
import { Answer } from "@/components/Answer";
import { Rail } from "@/components/Rail";
import { BookIcon, ChevronIcon, LayersIcon, SparkIcon, WrenchIcon } from "@/components/Icons";

type Company = { company: string; chunks: number; pages: number };
type Skill = { name: string; title: string; description: string; steps: number; created_at?: number };
type Report = { name: string; size: number };
type KbFile = { name: string; size: number; modified_at: number; company: string; markdown: boolean };
type RebuildJob = { id: string; status: string; step: string; error: string | null; started_at: number };

type Tab = "overview" | "files" | "skills" | "eval";

function fmtSize(bytes: number): string {
  if (bytes >= 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${bytes} B`;
}

/** 非 JSON 请求（上传/替换 PDF 原始字节、删除），复用 api() 的鉴权与错误语义。 */
async function rawApi(path: string, init: RequestInit = {}): Promise<any> {
  const headers = new Headers(init.headers || {});
  const token = getToken();
  if (token) headers.set("Authorization", `Bearer ${token}`);
  let res: Response;
  try {
    res = await fetch(path, { ...init, headers });
  } catch {
    throw new Error("无法连接后端服务，请确认服务已启动（在仓库根目录运行 ./start-all.sh）");
  }
  const text = await res.text();
  let data: any = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = null;
  }
  if (!res.ok) {
    throw new Error(typeof data?.detail === "string" ? data.detail : `请求失败（${res.status}）`);
  }
  return data;
}

export default function KnowledgeBasePage() {
  const [tab, setTab] = useState<Tab>("overview");
  const [stats, setStats] = useState<any>(null);
  const [skills, setSkills] = useState<Skill[]>([]);
  const [reports, setReports] = useState<Report[]>([]);
  const [files, setFiles] = useState<KbFile[]>([]);
  const [active, setActive] = useState<string>("");
  const [markdown, setMarkdown] = useState<string>("");
  const [error, setError] = useState<string>("");
  const [fileError, setFileError] = useState<string>("");
  const [companyInput, setCompanyInput] = useState<string>("");
  const [uploadName, setUploadName] = useState<string>("");
  const [busy, setBusy] = useState<string>(""); // upload | delete:{name} | rebuild
  const [rebuildJob, setRebuildJob] = useState<RebuildJob | null>(null);
  const pollRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const loadAll = useCallback(async () => {
    try {
      const [s, k, r, f] = await Promise.all([
        api("/api/v1/kb/stats"),
        api("/api/v1/kb/skills"),
        api("/api/v1/eval/reports"),
        api("/api/v1/kb/files"),
      ]);
      setStats(s);
      setSkills(k.skills || []);
      setReports(r.reports || []);
      setFiles(f.files || []);
    } catch (e: any) {
      setError(String(e?.message || e));
    }
  }, []);

  useEffect(() => {
    loadAll();
    return () => {
      if (pollRef.current) clearTimeout(pollRef.current);
    };
  }, [loadAll]);

  async function openReport(name: string) {
    setActive(name);
    setMarkdown("加载中…");
    const data = await api(`/api/v1/eval/reports/${name}`);
    setMarkdown(data.markdown || "");
  }

  function pollRebuild() {
    api("/api/v1/kb/rebuild/status")
      .then((d) => {
        const jobs: RebuildJob[] = d.jobs || [];
        const job = jobs[0] || null;
        setRebuildJob(job);
        if (job && job.status === "running") {
          pollRef.current = setTimeout(pollRebuild, 2000);
        } else if (job && job.status === "done") {
          loadAll();
        }
      })
      .catch(() => {
        /* 网络抖动时静默，下一轮会继续 */
      });
  }

  async function startRebuild() {
    setFileError("");
    setBusy("rebuild");
    try {
      await api("/api/v1/kb/rebuild", { method: "POST" });
      setRebuildJob({ id: "", status: "running", step: "queued", error: null, started_at: Date.now() });
      pollRebuild();
    } catch (e: any) {
      setFileError(String(e?.message || e));
    } finally {
      setBusy("");
    }
  }

  async function uploadFile(file: File) {
    if (!companyInput.trim()) {
      setFileError("请先填写公司名（写入 subset.csv 的 company_name）");
      return;
    }
    setFileError("");
    setBusy("upload");
    try {
      await rawApi(`/api/v1/kb/files?company=${encodeURIComponent(companyInput.trim())}&name=${encodeURIComponent(file.name)}`, {
        method: "POST",
        body: file,
      });
      setUploadName("");
      setCompanyInput("");
      await loadAll();
    } catch (e: any) {
      setFileError(String(e?.message || e));
    } finally {
      setBusy("");
    }
  }

  async function replaceFile(name: string, file: File) {
    if (!window.confirm(`用新文件替换「${name}」？替换后需重建索引才能生效。`)) return;
    setFileError("");
    setBusy(`replace:${name}`);
    try {
      await rawApi(`/api/v1/kb/files/${encodeURIComponent(name)}`, { method: "PUT", body: file });
      await loadAll();
    } catch (e: any) {
      setFileError(String(e?.message || e));
    } finally {
      setBusy("");
    }
  }

  async function deleteFile(name: string) {
    if (!window.confirm(`删除「${name}」？文件、markdown、分块都会被移除，并建议随后重建索引。`)) return;
    setFileError("");
    setBusy(`delete:${name}`);
    try {
      await rawApi(`/api/v1/kb/files/${encodeURIComponent(name)}`, { method: "DELETE" });
      await loadAll();
    } catch (e: any) {
      setFileError(String(e?.message || e));
    } finally {
      setBusy("");
    }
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
        {(error || fileError) && (
          <div className="mb-4 rounded-xl border border-rose-400/25 bg-rose-400/[0.06] px-3.5 py-2.5 text-[12.5px] text-rose-200">
            {error || fileError}
          </div>
        )}

        <div className="mb-5 inline-flex gap-1 rounded-full border border-white/[0.07] bg-white/[0.03] p-1">
          {([["overview", "概览", LayersIcon], ["files", "文件管理", WrenchIcon], ["skills", "方法库", SparkIcon], ["eval", "评估报告", BookIcon]] as const).map(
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

        {tab === "files" && (
          <div className="space-y-5">
            <div className="surface rounded-2xl p-4">
              <div className="mb-3 text-[12px] text-slate-400">
                知识库源文件（<code className="rounded bg-white/[0.07] px-1 py-0.5 text-[11px] text-teal-200">pdf_reports/</code>）。上传、替换或删除后，点击「重建索引」让改动进入检索。
              </div>
              <div className="flex flex-wrap items-end gap-3">
                <label className="flex flex-col gap-1.5 text-[11.5px] text-slate-500">
                  选择 PDF
                  <input
                    type="file"
                    accept="application/pdf,.pdf"
                    className="rounded-lg border border-white/10 bg-white/[0.04] px-2.5 py-2 text-[12.5px] text-slate-300 file:mr-2 file:rounded-md file:border-0 file:bg-teal-300/15 file:px-2 file:py-1 file:text-[12px] file:text-teal-200"
                    onChange={(e) => {
                      const f = e.target.files?.[0];
                      if (f) {
                        setUploadName(f.name);
                        uploadFile(f);
                      }
                    }}
                  />
                </label>
                <label className="flex flex-col gap-1.5 text-[11.5px] text-slate-500">
                  公司名
                  <input
                    type="text"
                    value={companyInput}
                    onChange={(e) => setCompanyInput(e.target.value)}
                    placeholder="例如：中芯国际"
                    className="rounded-lg border border-white/10 bg-white/[0.04] px-2.5 py-2 text-[12.5px] text-slate-200 outline-none placeholder:text-slate-600 focus:border-teal-300/40"
                  />
                </label>
                <button
                  onClick={startRebuild}
                  disabled={busy === "rebuild"}
                  className="rounded-lg border border-teal-300/25 bg-teal-300/[0.08] px-3.5 py-2 text-[12.5px] text-teal-200 transition hover:bg-teal-300/[0.14] disabled:opacity-50"
                >
                  {busy === "rebuild" ? "重建中…" : "重建索引"}
                </button>
              </div>
              {uploadName && busy === "upload" && (
                <div className="mt-3 text-[12px] text-slate-400">正在上传 {uploadName} …</div>
              )}
              {rebuildJob && rebuildJob.status === "running" && (
                <div className="mt-3 rounded-lg border border-sky-400/20 bg-sky-400/[0.06] px-3 py-2 text-[12px] text-sky-200">
                  重建进行中：{rebuildJob.step}（后台任务，可离开本页，几分钟后回来看结果）
                </div>
              )}
              {rebuildJob && rebuildJob.status === "failed" && (
                <div className="mt-3 rounded-lg border border-rose-400/25 bg-rose-400/[0.06] px-3 py-2 text-[12px] text-rose-200">
                  重建失败：{rebuildJob.error}
                </div>
              )}
            </div>

            <div className="surface overflow-hidden rounded-2xl">
              <div className="flex items-center justify-between border-b border-white/[0.06] px-4 py-2.5 text-[11px] uppercase tracking-wider text-slate-500">
                <span className="flex items-center gap-2">
                  <WrenchIcon size={12} /> 源文件（{files.length}）
                </span>
                <span className="normal-case tracking-normal text-slate-600">大小 / 修改时间 / 解析状态</span>
              </div>
              <table className="w-full text-[13px]">
                <thead>
                  <tr className="text-left text-[11px] text-slate-600">
                    <th className="px-4 py-2 font-normal">文件</th>
                    <th className="px-4 py-2 font-normal">公司</th>
                    <th className="px-4 py-2 font-normal">大小</th>
                    <th className="px-4 py-2 font-normal">解析</th>
                    <th className="px-4 py-2 font-normal">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {files.length === 0 && (
                    <tr className="border-t border-white/[0.05]">
                      <td colSpan={5} className="px-4 py-8 text-center text-[12.5px] text-slate-600">
                        还没有源文件，选择一个 PDF 上传。
                      </td>
                    </tr>
                  )}
                  {files.map((f) => (
                    <tr key={f.name} className="border-t border-white/[0.05] hover:bg-white/[0.02]">
                      <td className="max-w-[280px] truncate px-4 py-2.5 text-slate-200" title={f.name}>
                        {f.name}
                      </td>
                      <td className="px-4 py-2.5 text-slate-400">{f.company || <span className="text-slate-600">未关联</span>}</td>
                      <td className="px-4 py-2.5 font-mono text-[12px] text-slate-500">{fmtSize(f.size)}</td>
                      <td className="px-4 py-2.5">
                        <span
                          className={
                            "rounded-full px-2 py-0.5 text-[10.5px] " +
                            (f.markdown
                              ? "border border-teal-300/25 bg-teal-300/[0.08] text-teal-200"
                              : "border border-amber-300/25 bg-amber-300/[0.08] text-amber-200")
                          }
                        >
                          {f.markdown ? "已解析" : "待解析"}
                        </span>
                      </td>
                      <td className="px-4 py-2.5">
                        <div className="flex items-center gap-2">
                          <label
                            className="cursor-pointer text-[12px] text-sky-300 transition hover:text-sky-200"
                            title="用新 PDF 替换（保持文件名）"
                          >
                            替换
                            <input
                              type="file"
                              accept="application/pdf,.pdf"
                              className="hidden"
                              disabled={busy === `replace:${f.name}`}
                              onChange={(e) => {
                                const file = e.target.files?.[0];
                                if (file) replaceFile(f.name, file);
                                e.target.value = "";
                              }}
                            />
                          </label>
                          <button
                            onClick={() => deleteFile(f.name)}
                            disabled={busy === `delete:${f.name}`}
                            className="text-[12px] text-rose-300 transition hover:text-rose-200 disabled:opacity-50"
                          >
                            删除
                          </button>
                        </div>
                      </td>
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
                还没有沉淀的方法。用 <code className="rounded bg-white/[0.07] px-1.5 py-0.5 text-[12px] text-teal-200">finproof skill distill &lt;session&gt;</code> 生成。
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
