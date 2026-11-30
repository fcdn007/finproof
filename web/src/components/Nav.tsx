"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";

const LINKS = [
  { href: "/", label: "对话" },
  { href: "/kb", label: "知识库" },
];

export function Nav() {
  const pathname = usePathname();
  return (
    <nav className="flex items-center gap-1 rounded-lg border border-ink-600 bg-ink-800/60 p-1">
      {LINKS.map((l) => (
        <Link
          key={l.href}
          href={l.href}
          className={
            "rounded-md px-3 py-1.5 text-xs transition " +
            (pathname === l.href ? "bg-accent text-ink-900 font-medium" : "text-slate-400 hover:text-slate-200")
          }
        >
          {l.label}
        </Link>
      ))}
    </nav>
  );
}
