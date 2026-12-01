"use client";

/** 前端登录态：token + 用户信息存 localStorage，所有后端请求统一带 Bearer 头。 */

const TOKEN_KEY = "finproof.token";
const USER_KEY = "finproof.user";

export type AuthUser = {
  id: string;
  email: string;
  full_name?: string | null;
  role: string;
  is_active: boolean;
};

export function getToken(): string | null {
  if (typeof window === "undefined") return null;
  return window.localStorage.getItem(TOKEN_KEY);
}

export function getStoredUser(): AuthUser | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = window.localStorage.getItem(USER_KEY);
    return raw ? (JSON.parse(raw) as AuthUser) : null;
  } catch {
    return null;
  }
}

export function setSession(token: string, user: AuthUser) {
  window.localStorage.setItem(TOKEN_KEY, token);
  window.localStorage.setItem(USER_KEY, JSON.stringify(user));
}

export function clearSession() {
  window.localStorage.removeItem(TOKEN_KEY);
  window.localStorage.removeItem(USER_KEY);
}

/** 带鉴权头 + 401 自动清登录态 + JSON 错误信息的 fetch 封装。 */
export async function api<T = any>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers || {});
  const token = getToken();
  if (token) headers.set("Authorization", `Bearer ${token}`);
  if (init.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");

  let res: Response;
  try {
    res = await fetch(path, { ...init, headers });
  } catch {
    // 网络层失败（连接被拒/服务未启动），给出可操作的提示而不是浏览器原生 "Failed to fetch"
    throw new Error("无法连接后端服务，请确认服务已启动（在仓库根目录运行 ./start-all.sh）");
  }
  if (res.status === 401) clearSession();

  const text = await res.text();
  let data: any = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = null;
  }
  if (!res.ok) {
    const detail = typeof data?.detail === "string" ? data.detail : `请求失败（${res.status}）`;
    throw new Error(detail);
  }
  return data as T;
}

export async function login(email: string, password: string): Promise<AuthUser> {
  const data = await api<{ access_token: string; token_type: string }>("/api/v1/auth/login", {
    method: "POST",
    body: JSON.stringify({ username: email, password }),
  });
  const user = await api<AuthUser>("/api/v1/auth/me", {
    headers: { Authorization: `Bearer ${data.access_token}` },
  });
  setSession(data.access_token, user);
  return user;
}

export async function register(email: string, password: string, fullName?: string): Promise<AuthUser> {
  await api("/api/v1/auth/register", {
    method: "POST",
    body: JSON.stringify({ email, password, full_name: fullName || null }),
  });
  return login(email, password);
}
