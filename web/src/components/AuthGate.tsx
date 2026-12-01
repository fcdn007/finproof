"use client";

import { useEffect, useState } from "react";
import { AuthUser, api, getStoredUser, login, register, clearSession } from "@/lib/auth";

/** 登录门卫：未登录渲染登录/注册卡片，已登录才渲染孩子（Chat / 知识库）。 */
export function AuthGate({ children }: { children: React.ReactNode }) {
  const [user, setUser] = useState<AuthUser | null>(() => getStoredUser());
  const [checking, setChecking] = useState(true);
  const [mode, setMode] = useState<"login" | "register">("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [fullName, setFullName] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    (async () => {
      try {
        const me = await api<AuthUser>("/api/v1/auth/me");
        setUser(me);
      } catch {
        clearSession();
        setUser(null);
      } finally {
        setChecking(false);
      }
    })();
  }, []);

  if (checking) {
    return (
      <div className="flex h-dvh items-center justify-center">
        <div className="text-center">
          <div className="mx-auto h-8 w-8 animate-spin rounded-full border-2 border-teal-300/30 border-t-teal-300" />
          <p className="mt-3 text-[12.5px] text-slate-500">正在验证登录状态…</p>
        </div>
      </div>
    );
  }

  if (!user) {
    async function submit(e: React.FormEvent) {
      e.preventDefault();
      if (!email.trim() || !password) return;
      setBusy(true);
      setError("");
      try {
        const u = mode === "login" ? await login(email.trim(), password) : await register(email.trim(), password, fullName);
        setUser(u);
      } catch (err: any) {
        setError(String(err?.message || err));
      } finally {
        setBusy(false);
      }
    }

    return (
      <div className="flex min-h-dvh items-center justify-center px-4">
        <div className="w-full max-w-sm">
          <div className="mb-6 flex items-center gap-3">
            <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-gradient-to-br from-teal-300 to-sky-400 text-[16px] font-bold text-[#04121a]">R</div>
            <div>
              <div className="text-[15px] font-semibold tracking-[0.01em] text-white">RAG-cy</div>
              <div className="text-[11px] text-slate-500">财报智能问答 · 请登录后使用</div>
            </div>
          </div>

          <form onSubmit={submit} className="surface-strong rounded-2xl p-5">
            <div className="mb-4 inline-flex gap-1 rounded-full border border-white/[0.07] bg-white/[0.03] p-0.5">
              {([["login", "登录"], ["register", "注册"]] as const).map(([k, label]) => (
                <button
                  key={k}
                  type="button"
                  onClick={() => { setMode(k); setError(""); }}
                  className={
                    "rounded-full px-4 py-1 text-[12px] transition " +
                    (mode === k ? "bg-white/[0.09] text-white ring-1 ring-white/10" : "text-slate-500 hover:text-slate-300")
                  }
                >
                  {label}
                </button>
              ))}
            </div>

            <label className="mb-1.5 block text-[11px] text-slate-500">邮箱</label>
            <input
              type="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="you@example.com"
              autoComplete="email"
              className="mb-3 w-full rounded-lg border border-white/10 bg-white/[0.04] px-3 py-2 text-[13.5px] text-slate-100 outline-none transition focus:border-teal-300/40"
            />

            {mode === "register" && (
              <>
                <label className="mb-1.5 block text-[11px] text-slate-500">昵称（可选）</label>
                <input
                  value={fullName}
                  onChange={(e) => setFullName(e.target.value)}
                  placeholder="张三"
                  className="mb-3 w-full rounded-lg border border-white/10 bg-white/[0.04] px-3 py-2 text-[13.5px] text-slate-100 outline-none transition focus:border-teal-300/40"
                />
              </>
            )}

            <label className="mb-1.5 block text-[11px] text-slate-500">密码{mode === "register" ? "（至少 8 位）" : ""}</label>
            <input
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder="••••••••"
              autoComplete={mode === "login" ? "current-password" : "new-password"}
              className="mb-3 w-full rounded-lg border border-white/10 bg-white/[0.04] px-3 py-2 text-[13.5px] text-slate-100 outline-none transition focus:border-teal-300/40"
            />

            {error && (
              <div className="mb-3 rounded-lg border border-rose-400/25 bg-rose-400/[0.06] px-3 py-2 text-[12px] text-rose-200">
                {error}
              </div>
            )}

            <button
              type="submit"
              disabled={busy || !email.trim() || !password}
              className="accent-btn w-full rounded-lg py-2 text-[13px] font-medium transition disabled:opacity-50"
            >
              {busy ? "请稍候…" : mode === "login" ? "登录" : "注册并登录"}
            </button>
            <p className="mt-3 text-center text-[10.5px] leading-relaxed text-slate-600">
              第一个注册的账户自动成为管理员；不同账户的会话与长期记忆相互隔离
            </p>
          </form>
        </div>
      </div>
    );
  }

  return <>{children}</>;
}
