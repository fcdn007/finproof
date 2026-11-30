"use client";

import { useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import type { Reference } from "@/lib/types";
import { CheckIcon, CopyIcon } from "./Icons";

export function Answer({ text, references }: { text: string; references: Reference[] }) {
  const [copied, setCopied] = useState(false);

  async function copy() {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      setTimeout(() => setCopied(false), 1400);
    } catch { /* 忽略：非安全上下文下浏览器会拒绝 */ }
  }

  return (
    <div className="group/answer">
      <div className="prose-fin">
        <ReactMarkdown remarkPlugins={[remarkGfm]}>{text || ""}</ReactMarkdown>
      </div>

      {(references.length > 0 || text) && (
        <div className="mt-4 flex flex-wrap items-center gap-2 border-t border-white/[0.06] pt-3">
          {references.map((r, i) => (
            <span
              key={`${r.pdf_sha1}-${r.page_index}-${i}`}
              className="cite-chip"
              title={r.file_name || r.pdf_sha1 || ""}
            >
              <span className="opacity-60">[{i + 1}]</span>
              {String(r.pdf_sha1 || "").replace("stock_", "S")}
              <span className="opacity-50">·</span>p{(r.page_index ?? 0) + 1}
            </span>
          ))}
          <button
            onClick={copy}
            className="ml-auto flex items-center gap-1 rounded-md px-1.5 py-1 text-[11px] text-slate-500 opacity-0 transition hover:text-slate-300 group-hover/answer:opacity-100"
          >
            {copied ? <CheckIcon size={12} className="text-teal-300" /> : <CopyIcon size={12} />}
            {copied ? "已复制" : "复制"}
          </button>
        </div>
      )}
    </div>
  );
}
