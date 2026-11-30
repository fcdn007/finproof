"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { BookIcon, ChatIcon } from "./Icons";

const NAV = [
  { href: "/", label: "对话", Icon: ChatIcon },
  { href: "/kb", label: "知识库", Icon: BookIcon },
];

export function Rail() {
  const pathname = usePathname();

  return (
    <nav className="flex items-center gap-1.5">
      {NAV.map(({ href, label, Icon }) => {
        const active = pathname === href;
        return (
          <Link
            key={href}
            href={href}
            className={
              "group flex items-center gap-2 rounded-full px-3 py-1.5 text-[13px] transition " +
              (active
                ? "bg-white/[0.09] text-white ring-1 ring-white/10"
                : "text-slate-400 hover:bg-white/[0.05] hover:text-slate-200")
            }
          >
            <Icon size={14} className={active ? "text-teal-300" : "text-slate-500 group-hover:text-slate-300"} />
            {label}
          </Link>
        );
      })}
    </nav>
  );
}
