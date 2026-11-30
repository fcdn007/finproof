"use client";

import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import type { Reference } from "@/lib/types";

export function Answer({ text, references }: { text: string; references: Reference[] }) {
  return (
    <div className="prose-fin text-[15px] text-slate-100">
      <ReactMarkdown remarkPlugins={[remarkGfm]}>{text || "…"}</ReactMarkdown>
      {references.length > 0 && (
        <div className="mt-3 flex flex-wrap gap-2 border-t border-ink-600 pt-3">
          <span className="text-xs text-slate-500">引用</span>
          {references.map((r, i) => (
            <span
              key={`${r.pdf_sha1}-${r.page_index}-${i}`}
              className="rounded-md border border-ink-600 bg-ink-800 px-2 py-0.5 text-xs text-slate-300"
              title={r.file_name || r.pdf_sha1}
            >
              [{i + 1}] {r.pdf_sha1?.replace("stock_", "S")} · p{(r.page_index ?? 0) + 1}
            </span>
          ))}
        </div>
      )}
    </div>
  );
}
