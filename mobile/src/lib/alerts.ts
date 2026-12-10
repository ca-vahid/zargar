import type { AlertItem } from '../api/endpoints';

export interface AlertGroup { item: AlertItem; count: number; firstTs: string }

const KIND_LABEL: Record<string, string> = {
  TechniquePlanError: 'Plan alert', BrokerDisconnected: 'Broker link', BrokerConnected: 'Broker link',
  StandingOrder: 'Standing order', TradingHalted: 'Kill switch', TradingResumed: 'Kill switch',
};

/** What kind of alert this is, in a word or two (the journal's own type names are code). */
export function alertLabel(a: Pick<AlertItem, 'kind' | 'level'>): string {
  if (a.kind === 'alert') return a.level === 'error' ? 'Problem' : a.level === 'warning' ? 'Warning' : 'Note';
  return KIND_LABEL[a.kind] ?? a.kind.replace(/([a-z])([A-Z])/g, '$1 $2').replace(/^\w/, (c) => c.toUpperCase()).replace(/ (\w)/g, (m) => m.toLowerCase());
}

/** The same alert repeated (a broker link that drops every night, a position flagged every
 *  morning) becomes one row at its newest time with a count, so one noisy source cannot bury the rest. */
export function foldAlerts(items: AlertItem[]): AlertGroup[] {
  const out: AlertGroup[] = [];
  const seen = new Map<string, AlertGroup>();
  for (const a of items) {
    const key = `${a.kind}|${a.title}|${a.body}`;
    const prev = seen.get(key);
    if (prev) {
      prev.count += 1;
      prev.firstTs = a.ts;
    } else {
      const g = { item: a, count: 1, firstTs: a.ts };
      seen.set(key, g);
      out.push(g);
    }
  }
  return out;
}
