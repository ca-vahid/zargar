/** Persisted inputs only. A replay describes evidence quality, never execution permission. */
export interface ScoutLabSkill {
  name: string;
  title: string;
  state: "ok" | "missing" | "warning" | "skipped";
  detail: string;
  sources: string[];
}

export interface ScoutLabCandidate {
  id: string;
  ticker: string;
  lane: "claude" | "gpt" | "screen";
  original: "accepted" | "rejected" | "screen";
  verdict: "supported" | "review" | "incomplete";
  summary: string;
  thesis: string | null;
  invalidation: string | null;
  reasons: string[];
  evidenceCount: number;
  citations: { id: string; tool: string; quote: string }[];
  skills: ScoutLabSkill[];
  plan: { kind: string; reference: number; stop: number; targets: number[]; horizon: number } | null;
}

export interface ScoutLabLane {
  plans: number;
  filled: number;
  open: number;
  closed: number;
  pending: number;
  ordering: number;
  skipped: number;
  unfilled: number;
  validR: number;
  missingR: number;
  missingNet: number;
  closedNet: number | null;
  meanR: number | null;
  fillRate: number | null;
  skipCounts: Record<string, number>;
}

export interface ScoutLab {
  day: string | null;
  days: number;
  start: string;
  end: string;
  sessions: string[];
  modelSessions: string[];
  research: {
    version: string;
    runs: {
      lane: string; status: string; model: string | null; promptVersion: string | null;
      costUsd: number | null; toolCalls: number;
    }[];
    candidates: ScoutLabCandidate[];
    notes: string[];
  };
  metrics: {
    start: string;
    end: string;
    lanes: Record<"agent_claude" | "agent_gpt" | "agent_random" | "agent_screen", ScoutLabLane>;
    paper: ScoutLabLane;
    paperBySource: Record<string, ScoutLabLane>;
    matched: {
      assigned: number;
      validClosed: number;
      validClosedMeanDiffR: number | null;
      pairs: number;
      sessions: number;
      meanDiffR: number | null;
      naiveDiffR: number | null;
      excluded: Record<string, number>;
    };
    notes: string[];
  };
}
