import type { BrokerageAccount, BrokerageProvider, Brokerages } from "../types";
import { fmtCcy } from "./format";

/** A successful poll of SnapTrade does not prove every brokerage refreshed. */
export function hasSavedBalances(provider: BrokerageProvider) {
  return provider.disabled || provider.accounts.some(a => a.stale || !a.syncedAt);
}

export function staleBrokerages(brokerages?: Brokerages | null): string[] {
  return (brokerages?.providers ?? []).flatMap(p => p.disabled ? [] :
    p.accounts.filter(a=>!a.closed && (a.stale || !a.syncedAt) &&
      (a.cashPendingFx || a.positions.length>0 || Math.abs(a.cash)>0.005 || Math.abs(a.equity)>0.005 ||
       Math.abs(a.brokerTotal ?? 0)>0.005)).map(a=>p.broker+" · "+a.name));
}

/** Native per-currency cash line: "US$914.17 + C$67.31" (or the plain total). */
export function cashText(a: Pick<BrokerageAccount, "cash" | "currency" | "cashBalances">): string {
  const parts = (a.cashBalances ?? []).filter((b) => Math.abs(b.cash) > 0.004);
  if (parts.length > 1) return parts.map((b) => fmtCcy(b.cash, b.currency)).join(" + ");
  return fmtCcy(a.cash, a.currency);
}

/** Provider-level total across accounts; blends to CAD when currencies mix. */
export function providerTotal(
  accounts: BrokerageAccount[],
  usdCad: number | undefined,
): string {
  if (accounts.some(a=>a.cashPendingFx)) return "Awaiting FX";
  const by: Record<string, number> = {};
  for (const a of accounts) by[a.currency] = (by[a.currency] ?? 0) + a.equity;
  const entries = Object.entries(by).filter(([, v]) => Math.abs(v) > 0.005);
  if (entries.length === 0) return fmtCcy(0, accounts[0]?.currency ?? "CAD");
  if (entries.length === 1) return fmtCcy(entries[0][1], entries[0][0]);
  if (usdCad && usdCad > 0 && entries.every(([c]) => c === "CAD" || c === "USD")) {
    const cad = entries.reduce((sum, [c, v]) => sum + (c === "CAD" ? v : v * usdCad), 0);
    return `≈ ${fmtCcy(cad, "CAD")}`;
  }
  return entries.map(([c, v]) => fmtCcy(v, c)).join(" · ");
}
