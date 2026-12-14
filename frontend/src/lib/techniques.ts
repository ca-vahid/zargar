import { useEffect, useState } from "react";
import { api } from "./api";
import type { TechniqueInfo } from "../types";

// During startup or an unavailable registry, never remount an old trading desk.
const fallback: TechniqueInfo[] = [
  { id: "scout", label: "Scout", page: "scout", version: "", tabs: ["agent", "lab", "lanes"] },
  { id: "tip", label: "Tips", page: "inbox", version: "", tabs: ["tips", "sources"] },
  { id: "enhanced_market", label: "EM Options", page: "technique", version: "", tabs: [], retired: true },
  { id: "team2", label: "Team2", page: "team2", version: "", tabs: [], retired: true },
  { id: "options_cartel", label: "Options Cartel", page: "options_cartel", version: "", tabs: [], retired: true },
  { id: "flow", label: "Flow", page: "flow", version: "", tabs: [], retired: true },
];

/** Retired techniques (switched off) sort after every active one; order is otherwise the caller's. */
export function retiredLast<T extends { retired?: boolean }>(list: T[]): T[] {
  return [...list.filter((t) => !t.retired), ...list.filter((t) => t.retired)];
}

let cache: TechniqueInfo[] | null = null;
let inflight: Promise<TechniqueInfo[]> | null = null;

/** Registered techniques (GET /api/techniques), fetched once per page load. */
export function useTechniques(): TechniqueInfo[] {
  const [list, setList] = useState<TechniqueInfo[]>(cache ?? fallback);
  useEffect(() => {
    if (cache) { setList(cache); return; }
    inflight ??= api.techniques()
      .then((r) => { cache = Array.isArray(r) && r.length ? r : fallback; return cache; })
      .catch(() => fallback);
    let alive = true;
    inflight.then((r) => { if (alive) setList(r); });
    return () => { alive = false; };
  }, []);
  return list;
}
