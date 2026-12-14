import type { Page } from "../store";

/**
 * Minimal URL <-> state sync. The app has no router; this keeps the address bar
 * meaningful so a run can be linked, bookmarked and quoted:
 *
 *   /techniques/em                 EM Options — analyse tab
 *   /techniques/em/history         a tab (validation, chat, backtest, ...)
 *   /techniques/em/run/<runId>     one run, deep-linkable
 *   /techniques/em/chat/<threadId> one chat thread
 *   /techniques/tips[/<tab>]       the Tips page (was /inbox)
 *   /techniques/team2[/<tab>]      Team2 (was /team2)
 *   /techniques/flow[/<tab>]       Flow (was /flow)
 *   /trade, /journal, ...          the other pages
 *
 * The old paths (/technique/..., /inbox/..., /team2, /flow) still parse — bookmarks,
 * pushes and docs keep working — but every path the app WRITES is the /techniques form,
 * so the address bar names the technique the page belongs to (user 2026-09-04).
 *
 * Real paths (not hashes) because the server already falls through to
 * index.html for unknown paths.
 */

export const PAGES: Page[] = [
  "dashboard", "trade", "options", "inbox", "technique", "flow", "team2", "options_cartel", "scout", "armed", "standing", "watchlists",
  "portfolios", "ledger", "journal", "settings",
];
const OCC_RE = /^[A-Z]{1,6}\d{6}[CP]\d{8}$/;
export const TQ_TABS = ["analyse", "chat", "history", "backtest", "validation", "armed"] as const;
export type TqTab = (typeof TQ_TABS)[number];

// Pages with their own top-level tabs, so /inbox/sources, /flow/brief etc. are
// deep-linkable and survive F5. The FIRST entry is the default (bare /<page>).
export const PAGE_TABS: Partial<Record<Page, readonly string[]>> = {
  armed: ['live', 'attention', 'history'],
  inbox: ["tips", "approvals", "knowledge", "compose", "analyst", "inbox", "sources"],
  flow: ["reads", "brief"],
  team2: ["plans", "armed", "history", "validation"],
  options_cartel: ["plans", "armed", "history", "validation", "method", "settings", "desk"],
  scout: ["agent", "lab", "candidates", "lanes", "dossier", "status"],
};

export interface RouteState {
  page: Page;
  techniqueTab?: TqTab;
  runId?: string | null;
  /** armed page: /armed/<runId> opens that plan (phone sheet / desktop selection) */
  armedRunId?: string | null;
  threadId?: string | null;
  /** options page: /options/SPY, /options/SPY/2026-08-28, /options/c/<OCC> */
  optionsUnderlying?: string;
  optionsExpiry?: string | null;
  optionsContract?: string | null;
  /** a tabbed page's active tab (see PAGE_TABS): /inbox/sources, /flow/brief */
  pageTab?: string;
  /** flow page symbol drill-in: /flow/story/<symbol> */
  flowSymbol?: string | null;
  /** analyst run drill-in: /inbox/analyst/<runId> */
  analystRunId?: string | null;
  cartelRunId?: string | null;
}

/** URL slug <-> page for the technique family. */
export const TECHNIQUE_SLUGS: Record<string, Page> = { em: "technique", tips: "inbox", team2: "team2", flow: "flow", "options-cartel": "options_cartel", scout: "scout" };
const PAGE_SLUGS: Partial<Record<Page, string>> = { technique: "em", inbox: "tips", team2: "team2", flow: "flow", options_cartel: "options-cartel", scout: "scout" };

export function parseLocation(pathname = window.location.pathname): RouteState {
  const parts = pathname.split("/").filter(Boolean);
  if (parts[0] === "techniques") {
    // /techniques/<slug>/<rest…> is the same route as /<page>/<rest…>
    const page = TECHNIQUE_SLUGS[(parts[1] ?? "").toLowerCase()];
    if (!page) return { page: "technique", techniqueTab: "analyse" };
    return parseLocation("/" + [page, ...parts.slice(2)].join("/"));
  }
  const page = (PAGES as string[]).includes(parts[0]) ? (parts[0] as Page) : "dashboard";
  if (page === "options") {
    const a = (parts[1] ?? "").toUpperCase();
    if (a === "C" && parts[2]) {
      const occ = parts[2].toUpperCase();
      if (OCC_RE.test(occ)) {
        return { page, optionsContract: occ, optionsUnderlying: occ.match(/^[A-Z]{1,6}/)![0],
          optionsExpiry: `20${occ.slice(-15, -13)}-${occ.slice(-13, -11)}-${occ.slice(-11, -9)}` };
      }
    }
    if (a && a !== "C") {
      const exp = parts[2] && /^\d{4}-\d{2}-\d{2}$/.test(parts[2]) ? parts[2] : undefined;
      return { page, optionsUnderlying: a, ...(exp ? { optionsExpiry: exp } : {}) };
    }
    return { page };
  }
  if (page === "armed") return parts[1] && PAGE_TABS.armed!.includes(parts[1]) ? {page, pageTab:parts[1]} : parts[1] ? { page, armedRunId: parts[1] } : { page };
  if (page === "options_cartel" && parts[1] === "run" && parts[2]) {
    try { return {page, cartelRunId:decodeURIComponent(parts[2])}; }
    catch { return {page}; }
  }
  if (PAGE_TABS[page]) {
    if (page === "flow" && parts[1] === "story" && parts[2]) {
      return { page, flowSymbol: parts[2].toUpperCase() };
    }
    if (page === "inbox" && parts[1] === "analyst" && parts[2]) {
      return { page, pageTab: "analyst", analystRunId: parts[2] };
    }
    const tab = parts[1];
    return tab && PAGE_TABS[page]!.includes(tab) ? { page, pageTab: tab } : { page };
  }
  if (page !== "technique") return { page };

  const second = parts[1];
  // Armed moved to its own page — old /technique/armed links land there
  if (second === "armed") return { page: "armed" };
  if (second === "run" && parts[2]) return { page, techniqueTab: "analyse", runId: parts[2] };
  if (second === "chat") return { page, techniqueTab: "chat", threadId: parts[2] ?? null };
  if ((TQ_TABS as readonly string[]).includes(second)) return { page, techniqueTab: second as TqTab };
  return { page, techniqueTab: "analyse" };
}

export function buildPath(s: RouteState): string {
  const legacy = buildLegacyPath(s);
  const slug = PAGE_SLUGS[s.page];
  if (!slug) return legacy;
  // "/technique/validation" -> "/techniques/em/validation", "/inbox" -> "/techniques/tips"
  const rest = legacy.replace(new RegExp(`^/${s.page}`), "");
  return `/techniques/${slug}${rest}`;
}

function buildLegacyPath(s: RouteState): string {
  if (s.page === "options_cartel" && s.cartelRunId) return `/options_cartel/run/${encodeURIComponent(s.cartelRunId)}`;
  if (s.page === "options") {
    if (s.optionsContract) return `/options/c/${s.optionsContract}`;
    if (s.optionsUnderlying) {
      return `/options/${s.optionsUnderlying}${s.optionsExpiry ? `/${s.optionsExpiry}` : ""}`;
    }
    return "/options";
  }
  if (s.page === "armed") return s.armedRunId ? `/armed/${s.armedRunId}` : s.pageTab && s.pageTab !== 'live' ? `/armed/${s.pageTab}` : "/armed";
  if (s.page === "flow" && s.flowSymbol) return `/flow/story/${s.flowSymbol}`;
  if (s.page === "inbox" && s.pageTab === "analyst" && s.analystRunId) {
    return `/inbox/analyst/${s.analystRunId}`;
  }
  if (PAGE_TABS[s.page]) {
    const def = PAGE_TABS[s.page]![0];
    return s.pageTab && s.pageTab !== def ? `/${s.page}/${s.pageTab}` : `/${s.page}`;
  }
  if (s.page !== "technique") return `/${s.page}`;
  if (s.techniqueTab === "analyse" && s.runId) return `/technique/run/${s.runId}`;
  if (s.techniqueTab === "chat") return s.threadId ? `/technique/chat/${s.threadId}` : "/technique/chat";
  if (s.techniqueTab && s.techniqueTab !== "analyse") return `/technique/${s.techniqueTab}`;
  return "/technique";
}

/** Absolute link for sharing/copying. */
export function absoluteUrl(s: RouteState): string {
  return `${window.location.origin}${buildPath(s)}`;
}

/** Write the path without reloading. `push` adds a history entry (user
 *  navigation); otherwise the current entry is replaced (derived changes). */
export function syncUrl(s: RouteState, push = false): void {
  const next = buildPath(s);
  if (next === window.location.pathname) return;
  // each entry carries its in-app depth so pages can offer a Back button
  // that never walks out of the app (canGoBack)
  const idx = (window.history.state as { idx?: number } | null)?.idx ?? 0;
  if (push) window.history.pushState({ idx: idx + 1 }, "", next);
  else window.history.replaceState({ idx }, "", next);
}

/** True when the previous history entry is another page of this app. */
export function canGoBack(): boolean {
  return ((window.history.state as { idx?: number } | null)?.idx ?? 0) > 0;
}

export function onRouteChange(fn: (s: RouteState) => void): () => void {
  const handler = () => fn(parseLocation());
  window.addEventListener("popstate", handler);
  return () => window.removeEventListener("popstate", handler);
}

/** Copy text, falling back for non-secure contexts. Returns success. */
export async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    /* fall through to the legacy path */
  }
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}
