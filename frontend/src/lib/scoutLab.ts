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

export type ResearchLane = "claude" | "gpt";

export interface IndependentRun {
  lane: ResearchLane;
  version: string;
  model: string;
  status: "running" | "complete" | "error" | "budget" | "incomplete" | "skipped";
  reason?: string | null;
  startedAt: string;
  completedAt: string | null;
  costUsd: number | null;
  toolCalls: number;
  sources: {
    id: string; ticker: string; kind: "filings" | "announcements" | "reporting";
    title: string; publisher: string; url: string | null; publishedAt: string | null; format?: string; opened?: boolean;
    comparison?: { end: string; prior: string; revenueGrowthPct: number; operatingMarginChangePp?: number | null;
      grossMarginChangePp?: number | null } | null;
  }[];
  searches: { ticker: string; kind: string; status: string; count: number }[];
}

export interface IndependentReview {
  verdict: "take" | "pass" | "uncertain";
  thesis: string;
  counterevidence: string;
  changeOfView: string;
  citations: string[];
  quotes?: Record<string, string>;
  match: "matched" | "ineligible" | "unresolved" | "abstained";
}

export interface ResearchPick {
  candidateId: string;
  ticker: string;
  source: string;
  rank: number | null;
  reference: number | null;
  stop: number | null;
  targets: number[];
  horizon: number | null;
  origin: "saved" | "paperMirror";
  reviews: Record<ResearchLane, IndependentReview | null>;
  outcome: { status: string; netR: number | null };
}

export interface ResearchStats {
  plans: number; reviewed: number; take: number; pass: number; uncertain: number; missing: number;
  coverage: number | null;
  matched: number; matchedTake: number; matchedPass: number;
  unresolved: number; ineligible: number; matchedDays: number;
  baselineMeanR: number | null; policyMeanR: number | null; policyDeltaR: number | null;
  selectedMeanR: number | null; deltaR: number | null;
}

export interface StudyLeg {
  status: string; issue: string | null; attempts: number; qty: number | null; entry: number | null;
}

export interface IndependentResearch {
  followups?: { lane: string; ticker: string; verdict: string; timely: boolean; openingPct: number | null;
    marketPct: number | null; returns: (number | null)[]; benchmark: (number | null)[] }[];
  exitStudy?: { matched: number; unresolved: number; excluded: number; baseline: number | null; trailing: number | null;
    details?: {ticker: string; status: string; reason: string | null; paper: StudyLeg | null;
      standard: StudyLeg | null; trailing: StudyLeg | null}[] };
  tipSources?: { source: string; book: string; closed: number; days: number; meanPct: number; score: number | null }[];
  enabled: boolean;
  discoveryEnabled?: boolean;
  paperSelection?: "independent" | "mirror";
  discovery?: Record<ResearchLane, {
    nominated: number; supported: number; filled: number; closed: number; meanR: number | null;
    ideas: (ResearchPick & { question: string; overlap: boolean })[];
  }>;
  day: string | null;
  sessions: string[];
  runs: IndependentRun[];
  shortlist: ResearchPick[];
  window: {
    start: string; end: string; daysWithShortlist: number; plans: number;
    lanes: Record<ResearchLane, ResearchStats>;
  };
  notes: string[];
}

export interface ScoutLab {
  day: string | null;
  days: number;
  start: string;
  end: string;
  sessions: string[];
  modelSessions: string[];
  independent?: IndependentResearch;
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
