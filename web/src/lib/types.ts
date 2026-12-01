export type Mode = "auto" | "reactive" | "deliberative" | "rag";

export type TraceItem = { node: string; label: string; seconds?: number; steps?: number };
export type ToolItem = { name: string; args?: Record<string, unknown>; status: "start" | "end"; seconds?: number; error?: boolean };
export type Reference = { pdf_sha1?: string; page_index?: number; file_name?: string };
export type MemoryStats = Record<string, number | string>;

export type ChatRequest = {
  question: string;
  session_id: string;
  mode: Mode;
  kind?: string;
  company?: string | null;
  model?: string | null;
  max_turns?: number;
  long_term_k?: number;
  no_summary?: boolean;
};

export type AssistantTurn = {
  id: string;
  question: string;
  answer: string;
  streaming: boolean;
  trace: TraceItem[];
  tools: ToolItem[];
  references: Reference[];
  memory?: MemoryStats;
  mode?: string;
  processingMode?: string;
  queryType?: string;
  elapsed?: number;
  findings?: { goal: string; answer: string }[];
  model?: string;
  error?: string;
};
