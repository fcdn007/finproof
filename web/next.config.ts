import type { NextConfig } from "next";

// 后端地址：开发时由 NEXT_PUBLIC_API_BASE 覆盖，默认本地 8000
const API_BASE = process.env.API_BASE || "http://127.0.0.1:8000";

const nextConfig: NextConfig = {
  async rewrites() {
    return [{ source: "/api/:path*", destination: `${API_BASE}/api/:path*` }];
  },
};

export default nextConfig;
