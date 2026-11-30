/** 内联线性图标（避免引入图标库，保持 0 依赖）。 */
type P = { className?: string; size?: number };

const base = (size = 16, className = "") => ({
  width: size,
  height: size,
  viewBox: "0 0 24 24",
  fill: "none",
  stroke: "currentColor",
  strokeWidth: 1.7,
  strokeLinecap: "round" as const,
  strokeLinejoin: "round" as const,
  className,
});

export const SendIcon = ({ className, size = 16 }: P) => (
  <svg {...base(size, className)}><path d="M4.5 12 19 5l-4 15-4-6-6.5-2Z" /></svg>
);
export const StopIcon = ({ className, size = 14 }: P) => (
  <svg {...base(size, className)}><rect x="6" y="6" width="12" height="12" rx="2.5" fill="currentColor" stroke="none" /></svg>
);
export const SparkIcon = ({ className, size = 16 }: P) => (
  <svg {...base(size, className)}><path d="M12 3v4M12 17v4M3 12h4M17 12h4M6 6l2.5 2.5M15.5 15.5 18 18M18 6l-2.5 2.5M8.5 15.5 6 18" /></svg>
);
export const BoltIcon = ({ className, size = 16 }: P) => (
  <svg {...base(size, className)}><path d="M13 3 5 14h6l-1 7 8-11h-6l1-7Z" /></svg>
);
export const BrainIcon = ({ className, size = 16 }: P) => (
  <svg {...base(size, className)}><path d="M9 4a3 3 0 0 0-3 3 3 3 0 0 0-1 5.8V16a3 3 0 0 0 4 2.8M15 4a3 3 0 0 1 3 3 3 3 0 0 1 1 5.8V16a3 3 0 0 1-4 2.8M9 4v16M15 4v16" /></svg>
);
export const LayersIcon = ({ className, size = 16 }: P) => (
  <svg {...base(size, className)}><path d="m12 3 9 5-9 5-9-5 9-5Z" /><path d="m3 13 9 5 9-5" /></svg>
);
export const ChatIcon = ({ className, size = 16 }: P) => (
  <svg {...base(size, className)}><path d="M20 12a8 8 0 1 1-3.2-6.4L20 4l-.9 3.6A8 8 0 0 1 20 12Z" /><path d="M8.5 12h.01M12 12h.01M15.5 12h.01" /></svg>
);
export const BookIcon = ({ className, size = 16 }: P) => (
  <svg {...base(size, className)}><path d="M4 5.5A2.5 2.5 0 0 1 6.5 3H19v15H6.5A2.5 2.5 0 0 0 4 20.5V5.5Z" /><path d="M4 20.5A2.5 2.5 0 0 1 6.5 18H19v3H6.5A2.5 2.5 0 0 1 4 20.5Z" /></svg>
);
export const ChevronIcon = ({ className, size = 14 }: P) => (
  <svg {...base(size, className)}><path d="m9 6 6 6-6 6" /></svg>
);
export const CopyIcon = ({ className, size = 14 }: P) => (
  <svg {...base(size, className)}><rect x="9" y="9" width="11" height="11" rx="2.5" /><path d="M7 15H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h7a2 2 0 0 1 2 2v1" /></svg>
);
export const CheckIcon = ({ className, size = 14 }: P) => (
  <svg {...base(size, className)}><path d="m5 13 4.5 4.5L19 7" /></svg>
);
export const ResetIcon = ({ className, size = 14 }: P) => (
  <svg {...base(size, className)}><path d="M4 10a8 8 0 1 1 2.3 6.3M4 4v6h6" /></svg>
);
export const WrenchIcon = ({ className, size = 12 }: P) => (
  <svg {...base(size, className)}><path d="M14.5 6.5a3.5 3.5 0 0 0 4.4 4.4L21 13l-8 8-2.1-2.1a3.5 3.5 0 0 0-4.4-4.4L3 11l8-8 3.5 3.5Z" /></svg>
);
