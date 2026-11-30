import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "RAG-cy · 财报智能问答",
  description: "企业级财报智能问答系统：MinerU 解析 + 混合检索 + 三层混合智能体",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="zh-CN">
      <body className="min-h-screen antialiased">{children}</body>
    </html>
  );
}
