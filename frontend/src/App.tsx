import { ExitHost } from "./components/ExitPlans";
import { StandingPage } from "./pages/StandingPage";
import { useWorkspace } from "./lib/workspace";
import { lazy, Suspense, useEffect, useState } from "react";
import { Splash } from "./components/Splash";
import { TopBar } from "./components/TopBar";
import { Sidebar } from "./components/Sidebar";
import { Toasts } from "./components/Toasts";
import { DashboardPage } from "./pages/DashboardPage";
import { TradePage } from "./pages/TradePage";
import { InboxPage } from "./pages/InboxPage";
import { PortfoliosPage } from "./pages/PortfoliosPage";
import { JournalPage, TechniqueArchive } from "./pages/JournalPage";
import { useTechniques } from "./lib/techniques";
import { LedgerPage } from "./pages/LedgerPage";
import { ArmedPage } from "./pages/ArmedPage";
import { WatchlistsPage } from "./pages/WatchlistsPage";
import { api } from "./lib/api";
import { SettingsPage } from "./pages/SettingsPage";
// the desk-only pages (and their Highcharts/LLM streaming code) load on demand —
// a phone opening the Now screen should not download the Validation tab
const TechniquePage = lazy(() => import("./pages/TechniquePage").then((m) => ({ default: m.TechniquePage })));
const OptionsPage = lazy(() => import("./pages/OptionsPage").then((m) => ({ default: m.OptionsPage })));
const FlowPage = lazy(() => import("./pages/FlowPage").then((m) => ({ default: m.FlowPage })));
const Team2Page = lazy(() => import("./pages/Team2Page").then((m) => ({ default: m.Team2Page })));
const ScoutPage = lazy(() => import("./pages/ScoutPage").then((m) => ({ default: m.ScoutPage })));
const OptionsCartelPage = lazy(() => import("./pages/OptionsCartelPage").then(m => ({ default: m.OptionsCartelPage })));
import { useStore } from "./store";
import { buildPath, onRouteChange, parseLocation, syncUrl } from "./lib/routing";
import { PageErrorBoundary } from "./components/PageErrorBoundary";
import { clientKind, useViewport } from "./lib/viewport";
import { TabBar } from "./components/TabBar";
import { LoginPage } from "./pages/LoginPage";
import { reconnectWS } from "./lib/ws";

const otherDesks = { technique: TechniquePage, flow: FlowPage, team2: Team2Page, options_cartel: OptionsCartelPage };

function OtherDesk({ page }: { page: keyof typeof otherDesks }) {
  const info = useTechniques().find(t => t.page === page);
  const setPage = useStore(s => s.setPage);
  if (!info || info.retired) return (
    <section aria-label="Archived technique">
      <h2 className="page-title">{info?.label ?? "Technique"} · Archive</h2>
      <div className="panel mb tech-archive">
        <p>This link opens historical records. Check Portfolio for existing holdings and orders.</p>
        <div style={{display: "flex", flexWrap: "wrap", gap: 8, marginBottom: 16}}>
          <button type="button" className="ghost-btn" onClick={() => setPage("scout")}>Open Scout</button>
          <button type="button" className="ghost-btn" onClick={() => setPage("inbox")}>Open Tips</button>
          <button type="button" className="ghost-btn" onClick={() => setPage("journal")}>Journal</button>
        </div>
        {info && <TechniqueArchive id={info.id} />}
      </div>
    </section>
  );
  const Desk = otherDesks[page];
  return <Suspense fallback={<div className="state-note">loading…</div>}><Desk /></Suspense>;
}

export default function App() {
  const auth = useStore((s) => s.auth);
  const setAuth = useStore((s) => s.setAuth);
  const [preview, setPreview] = useState(false);
  // who am I? (public endpoints) — decides between the login screen and the app
  useEffect(() => {
    (async () => {
      try {
        const cfg = await api.authConfig();
        setPreview(cfg.readOnlyPreview === true);
        const me = await api.authMe();
        setAuth({ checked: true, required: cfg.required, user: me.user, googleClientId: cfg.googleClientId,
          providers: cfg.providers, sessionDays: cfg.sessionDays });
      } catch {
        setAuth({ checked: true });
      }
    })();
  }, [setAuth]);
  const signedIn = auth.checked && (!auth.required || !!auth.user);
  // armed fleet powers the sidebar badge and the dashboard widget on every page
  useEffect(() => {
    if (!signedIn) return;
    api.techniqueArmed(clientKind() === "phone").then((a) => useStore.getState().setTechniqueArmed(a)).catch(() => undefined);
  }, [signedIn]);
  // a fresh sign-in gets a fresh socket + snapshot
  const wasSignedIn = useState({ v: false })[0];
  useEffect(() => {
    if (signedIn && wasSignedIn.v === false && auth.checked) { wasSignedIn.v = true; if (auth.required) reconnectWS(); }
    if (!signedIn) wasSignedIn.v = false;
  }, [signedIn, auth.checked, auth.required, wasSignedIn]);
  const page = useStore((s) => s.page);
  const techniqueTab = useStore((s) => s.techniqueTab);
  const techniqueRunId = useStore((s) => s.techniqueFocusRunId);
  const chatThreadId = useStore((s) => s.chatActiveThreadId);
  const optionsUnderlying = useStore((s) => s.optionsUnderlying);
  const optionsExpiry = useStore((s) => s.optionsExpiry);
  const optionsContract = useStore((s) => s.optionsContract);
  const pageTab = useStore((s) => s.pageTab);
  const flowFocusSymbol = useStore((s) => s.flowFocusSymbol);
  const cartelRunId = useStore(s => s.cartelRunId);
  const analystFocusRunId = useStore((s) => s.analystFocusRunId);
  const applyRoute = useStore((s) => s.applyRoute);
  const [routeApplied, setRouteApplied] = useState(false);

  // URL is the source of truth on load and on back/forward; state drives it after.
  useEffect(() => {
    applyRoute(parseLocation());
    setRouteApplied(true);
    return onRouteChange(applyRoute);
  }, [applyRoute]);

  useEffect(() => {
    if (!routeApplied) return; // Do not push the initial default state over a direct URL.
    const next = { page, techniqueTab, runId: techniqueRunId, threadId: chatThreadId,
      optionsUnderlying, optionsExpiry, optionsContract, pageTab, flowSymbol: flowFocusSymbol,
      analystRunId: analystFocusRunId, cartelRunId };
    // pushState only when the destination really changes, so back/forward walks
    // the places the user visited rather than every incidental state write.
    syncUrl(next, buildPath(next) !== window.location.pathname);
  }, [routeApplied, page, techniqueTab, techniqueRunId, chatThreadId, optionsUnderlying, optionsExpiry, optionsContract, pageTab, flowFocusSymbol, analystFocusRunId, cartelRunId]);
  const halt = useStore((s) => s.halt);
  const driftWarnings = useStore((s) => s.driftWarnings);
  const openJournal = useStore((s) => s.openJournal);
  const dismissDrift = useStore((s) => s.dismissDrift);
  const setPage = useStore((s) => s.setPage);
  const theme = useStore((s) => s.settings["ui.theme"] ?? "light");
  const accent = useStore((s) => s.settings["ui.accent"] ?? "#5b8cff");
  const density = useStore((s) => s.settings["ui.density"] ?? "comfortable");
  const mode = useWorkspace();   // the VIEW (W6.5) - not real-order routing

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    document.documentElement.dataset.density = density;
    document.documentElement.dataset.mode = mode;
    document.documentElement.style.setProperty("--accent", accent);
  }, [theme, accent, density, mode]);

  const { isPhone, isTablet } = useViewport();
  // every hook above the sign-in gate: an early return before a hook changes the hook
  // count between renders (React #310, blank page once the auth check resolved)
  const [sideCollapsed, setSideCollapsed] = useState(() => {
    const stored = localStorage.getItem("zargar_side_collapsed");
    if (stored !== null) return stored === "1";
    return window.matchMedia("(max-width: 1023px)").matches; // tablets start on the icon rail
  });
  if (!auth.checked) return <div className="login login--wait"><div className="spinner" /></div>;
  if (!signedIn) return <LoginPage />;
  void isTablet;
  return (
    <div className={`app ${isPhone ? "app--phone" : ""}`}>
      <Splash />
      <TopBar />
      <div className="banners">
        {preview && <div className="review-only" role="status">
          Read-only preview · Simulated prices · No broker connection
        </div>}
        {halt.engaged && (
          <div className="halt-banner" role="alert">
            <span>KILL SWITCH ENGAGED — {halt.reason || "all order submission blocked"}</span>
            <button className="link-btn" onClick={() => openJournal("risk")}>
              view in journal
            </button>
          </div>
        )}
        {driftWarnings.map((d) => (
          <div key={d.portfolioId} className="drift-banner" role="status">
            <span>
              {d.name} {d.lossPct.toFixed(2)}% today — market drift, no zargar trades;
              trading is NOT halted
            </span>
            <button className="link-btn" onClick={() => setPage("portfolios")}>details</button>
            <button className="link-btn" onClick={() => dismissDrift(d.portfolioId)}
              aria-label={`Dismiss ${d.name} drift warning`}>
              dismiss
            </button>
          </div>
        ))}
      </div>
      <div className={`main ${sideCollapsed ? "side-collapsed" : ""}`}>
        {!isPhone && (
          <Sidebar collapsed={sideCollapsed} onToggleCollapse={() => { const next = !sideCollapsed; localStorage.setItem("zargar_side_collapsed", next ? "1" : "0"); setSideCollapsed(next); }} />
        )}
        <div className="content">
          <PageErrorBoundary page={page}>
          {page === "dashboard" && <DashboardPage />}
          {page === "trade" && <TradePage />}
          {page === "options" && <Suspense fallback={<div className="state-note">loading…</div>}><OptionsPage /></Suspense>}
          {page === "inbox" && <InboxPage />}
          {page === "portfolios" && <PortfoliosPage />}
          {page === "ledger" && <LedgerPage />}
          {page === "journal" && <JournalPage />}
          {page === "settings" && <SettingsPage />}
          {(page === "technique" || page === "flow" || page === "team2" || page === "options_cartel")
            && <OtherDesk page={page} />}
          {page === "scout" && <Suspense fallback={<div className="state-note">loading…</div>}><ScoutPage /></Suspense>}
          {page === "armed" && <ArmedPage />}
          {page === "standing" && <StandingPage />}
          {page === "watchlists" && <WatchlistsPage />}
          </PageErrorBoundary>
        </div>
      </div>
      <ExitHost />
      <Toasts />
      {isPhone && <TabBar />}
    </div>
  );
}
