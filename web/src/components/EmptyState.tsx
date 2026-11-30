"use client";

import { BoltIcon, BrainIcon, LayersIcon, SparkIcon } from "./Icons";

const SUGGESTIONS = [
  { icon: BoltIcon, title: "单点事实", text: "中芯国际 2024 年营业收入是多少？" },
  { icon: BrainIcon, title: "多步分析", text: "分析 2024 年盈利能力变化及原因，并结合产能利用率说明" },
  { icon: LayersIcon, title: "跨报告核对", text: "2024 年全年毛利率在不同研报里口径一致吗？" },
];

export function EmptyState({ onPick }: { onPick: (q: string) => void }) {
  return (
    <div className="mx-auto flex max-w-2xl flex-col items-center pt-16 text-center">
      <div className="mb-5 flex h-14 w-14 items-center justify-center rounded-2xl bg-gradient-to-br from-teal-300/20 to-sky-400/20 ring-1 ring-white/10">
        <SparkIcon size={26} className="text-teal-200" />
      </div>
      <h1 className="text-[26px] font-semibold tracking-[0.01em] text-white">
        问一份财报，得到有出处的答案
      </h1>
      <p className="mt-2 max-w-md text-[13.5px] leading-relaxed text-slate-500">
        MinerU 解析 9 份中芯国际研报 · 377 个分块 · 父页面补全与 LLM 重排，
        每个结论都能回溯到 PDF 页码。
      </p>

      <div className="mt-8 grid w-full gap-2.5 sm:grid-cols-3">
        {SUGGESTIONS.map(({ icon: Icon, title, text }) => (
          <button
            key={title}
            onClick={() => onPick(text)}
            className="group surface rounded-xl p-3.5 text-left transition hover:border-white/20 hover:bg-white/[0.06]"
          >
            <div className="flex items-center gap-1.5 text-[11px] text-teal-300/80">
              <Icon size={12} />
              {title}
            </div>
            <div className="mt-1.5 text-[12.6px] leading-relaxed text-slate-400 group-hover:text-slate-200">
              {text}
            </div>
          </button>
        ))}
      </div>
    </div>
  );
}
