import type { AlertItem } from '../src/api/endpoints';
import type { BrokerState, Portfolio } from '../src/api/types';
import { brokerCash, withBrokerCash } from '../src/hooks/useBooks';
import { alertLabel, foldAlerts } from '../src/lib/alerts';
import { bookLabel, dayMovePct, liftEmptyCurve, visibleBooks } from '../src/lib/books';
import { routeForWebPath } from '../src/lib/links';
import { versionLabel } from '../src/lib/updates';

const book = (over: Partial<Portfolio>): Portfolio =>
  ({ id: 'ib', name: 'Live (IBKR)', kind: 'live', cash: 0, equity: 0, startingCash: 0, baseCurrency: 'USD', venue: 'ibkr', ...over });
const broker = (cash: Record<string, number>, portfolioId = 'ib'): BrokerState =>
  ({ feed: 'x', feedConnected: true, mode: 'live', ibkr: { portfolioId, account: 'U1', syncedAt: '', bookCurrency: 'USD', cashByCurrency: cash, spendable: 0 } });

describe('an IBKR account whose book has no cash on record yet', () => {
  it('takes the cash the broker reports, converted into the book currency', () => {
    expect(brokerCash(book({}), broker({ CAD: 3000 }), 1.5)).toBeCloseTo(2000);
    expect(brokerCash(book({}), broker({ CAD: 3000, USD: 100 }), 1.5)).toBeCloseTo(2100);
  });
  it('adds nothing without a rate, for another book, or once the book has its own cash', () => {
    expect(brokerCash(book({}), broker({ CAD: 3000 }), null)).toBeNull();
    expect(brokerCash(book({ id: 'other' }), broker({ CAD: 3000 }), 1.5)).toBeNull();
    expect(brokerCash(book({ cash: 250 }), broker({ CAD: 3000 }), 1.5)).toBeNull();
    expect(brokerCash(book({}), broker({}), 1.5)).toBeNull();
    expect(brokerCash(book({}), null, 1.5)).toBeNull();
  });
  it('keeps the account in the Live lists instead of dropping it as empty', () => {
    const all = [book({})];
    expect(visibleBooks(all, 'live')).toHaveLength(0);
    const seen = visibleBooks(withBrokerCash(all, broker({ CAD: 3000 }), 1.5), 'live');
    expect(seen).toHaveLength(1);
    expect(seen[0].equity).toBeCloseTo(2000);
    expect(seen[0].dayStart).toBeCloseTo(2000); // cash: no move today
  });
  it('holds an all-zero curve at what the book is worth', () => {
    expect(liftEmptyCurve([[1, 0], [2, 0]], 2000)).toEqual([[1, 2000], [2, 2000]]);
    expect(liftEmptyCurve([[1, 0], [2, 1990], [3, 0]], 2000)).toEqual([[2, 1990], [3, 0]]);
    expect(liftEmptyCurve([[1, 0]], 0)).toEqual([[1, 0]]);
  });
});

const alert = (over: Partial<AlertItem>): AlertItem =>
  ({ id: String(Math.random()), ts: '2026-11-15T07:45:00Z', kind: 'BrokerDisconnected', level: 'error', title: 'Broker disconnected: ibkr', body: '', ...over });

describe('alerts', () => {
  it('folds a run of the same alert into one row with a count', () => {
    const g = foldAlerts([
      alert({ ts: '3' }), alert({ ts: '2' }), alert({ ts: '1' }),
      alert({ kind: 'TechniquePlanError', title: 'INTC: armed plan alert', body: 'stale bars', ts: '0' }),
      alert({ ts: '-1' }),
    ]);
    expect(g.map((x) => x.count)).toEqual([4, 1]); // the same alert folds wherever it sits in the list
    expect(g[0].item.ts).toBe('3');
    expect(g[0].firstTs).toBe('-1');
  });
  it('names a kind in plain words', () => {
    expect(alertLabel({ kind: 'TechniquePlanError', level: 'warning' })).toBe('Plan alert');
    expect(alertLabel({ kind: 'BrokerDisconnected', level: 'error' })).toBe('Broker link');
    expect(alertLabel({ kind: 'alert', level: 'error' })).toBe('Problem');
    expect(alertLabel({ kind: 'TipIntakeStalled', level: 'error' })).toBe('Tip intake stalled');
  });
  it('opens the standing orders screen from its notification', () => {
    expect(routeForWebPath('/standing')).toBe('/orders?tab=standing');
  });
});

describe('the version a person sees', () => {
  it('names an over-the-air update by the day it was published', () => {
    expect(versionLabel('0.1.0', { embedded: false, publishedAt: new Date(2026, 10, 18, 9) })).toBe('0.1.0 · Nov 18');
    expect(versionLabel('0.1.0', { embedded: true, publishedAt: new Date(2026, 10, 18) })).toBe('0.1.0');
    expect(versionLabel('0.1.0', { embedded: false, publishedAt: null })).toBe('0.1.0');
  });
});

describe('account names and margin accounts', () => {
  it('says a broker account name the short way', () => {
    expect(bookLabel('Qtrade Direct Investing Q5A29DWF - USD (Margin)')).toBe('Qtrade USD (Margin)');
    expect(bookLabel('Qtrade Direct Investing Q5A2DLDE - CAD (Margin)')).toBe('Qtrade CAD (Margin)');
    expect(bookLabel('Wealthsimple Trade (Personal)')).toBe('Wealthsimple (Personal)');
    expect(bookLabel('Webull (Cash)')).toBe('Webull (Cash)');
    expect(bookLabel('Live (IBKR)')).toBe('Live (IBKR)');
    expect(bookLabel('Tips Practice 09-28')).toBe('Tips Practice 09-28');
  });
  it('signs the day move of an account worth less than nothing by the move', () => {
    expect(dayMovePct({ equity: -900, dayStart: -1000 })).toBeCloseTo(10);
    expect(dayMovePct({ equity: -1100, dayStart: -1000 })).toBeCloseTo(-10);
    expect(dayMovePct({ equity: 1100, dayStart: 1000 })).toBeCloseTo(10);
  });
});
