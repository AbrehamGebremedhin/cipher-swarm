import { useEffect, useState } from "react";
import { detectSource, type Source } from "./engine/source";
import { History } from "./pages/History";
import { Live } from "./pages/Live";
import { RunPage } from "./pages/RunPage";

export type Route =
  | { page: "live"; db?: string; run?: string }
  | { page: "history" }
  | { page: "run"; db: string; run: string };

export function parseRoute(hash: string): Route {
  const parts = hash.replace(/^#\/?/, "").split("/").filter(Boolean).map(decodeURIComponent);
  if (parts[0] === "history") return { page: "history" };
  if (parts[0] === "run" && parts.length >= 3) return { page: "run", db: parts[1], run: parts.slice(2).join("/") };
  if (parts[0] === "live" && parts.length >= 3) return { page: "live", db: parts[1], run: parts.slice(2).join("/") };
  return { page: "live" };
}

export const href = {
  live: (db?: string, run?: string) => (db && run ? `#/live/${encodeURIComponent(db)}/${encodeURIComponent(run)}` : "#/live"),
  history: () => "#/history",
  run: (db: string, run: string) => `#/run/${encodeURIComponent(db)}/${encodeURIComponent(run)}`,
};

// The route lives in memory and the URL hash mirrors it when the page allows that (deep links, back button).
// Some embedding frames ignore hash changes, so in-app links are intercepted rather than left to the browser.
let current = location.hash;
const routeListeners = new Set<() => void>();

export function go(h: string) {
  if (h === current) return;
  current = h;
  try {
    if (location.hash !== h) history.pushState(null, "", h);
  } catch {
    /* frame refuses URL changes: the in-memory route still works */
  }
  routeListeners.forEach((f) => f());
}

function useRoute(): Route {
  const [route, setRoute] = useState<Route>(() => parseRoute(current));
  useEffect(() => {
    const sync = () => setRoute(parseRoute(current));
    const fromUrl = () => {
      current = location.hash;
      sync();
    };
    const onClick = (e: MouseEvent) => {
      if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      const a = (e.target as Element | null)?.closest?.('a[href^="#/"]');
      if (!a) return;
      e.preventDefault();
      go(a.getAttribute("href")!);
    };
    routeListeners.add(sync);
    window.addEventListener("hashchange", fromUrl);
    window.addEventListener("popstate", fromUrl);
    document.addEventListener("click", onClick);
    return () => {
      routeListeners.delete(sync);
      window.removeEventListener("hashchange", fromUrl);
      window.removeEventListener("popstate", fromUrl);
      document.removeEventListener("click", onClick);
    };
  }, []);
  return route;
}

function Logo() {
  return (
    <svg width="22" height="22" viewBox="0 0 32 32" aria-hidden="true">
      <rect width="32" height="32" rx="7" fill="#1f1f1d" stroke="rgba(255,255,255,.14)" />
      <path d="M7 21.5l5-11 6 7.5 6-6" stroke="#3987e5" strokeWidth="2.6" fill="none" strokeLinecap="round" strokeLinejoin="round" />
      <circle cx="12" cy="10.5" r="2.4" fill="#d95926" />
      <circle cx="18" cy="18" r="2.4" fill="#199e70" />
      <circle cx="24" cy="12" r="2.4" fill="#9085e9" />
    </svg>
  );
}

export function App() {
  const route = useRoute();
  const [source, setSource] = useState<Source | null>(null);

  useEffect(() => {
    void detectSource().then((s) => {
      setSource(s);
      if (s.kind === "static" && !current.startsWith("#/run")) go(href.history());
    });
  }, []);

  const tab = route.page === "history" || (route.page === "run") ? "history" : "live";

  return (
    <div className="app">
      <header className="topbar">
        <a className="brand" href="#/live" aria-label="Swarm Ledger home">
          <Logo />
          <span>Swarm Ledger</span>
        </a>
        <nav aria-label="Sections">
          <a href={href.live()} aria-current={tab === "live" ? "page" : undefined}>
            Live
          </a>
          <a href={href.history()} aria-current={tab === "history" ? "page" : undefined}>
            History
          </a>
        </nav>
        <span className="spacer" />
        {source && (
          <span className={`pill ${source.kind === "api" ? "info" : ""}`} title={source.kind === "api" ? "Connected to ui/serve.py (read-only)" : "Static export: replay only"}>
            {source.kind === "api" ? "read-only server" : "static export"}
          </span>
        )}
      </header>
      <main className="page" id="main">
        {!source ? (
          <div className="empty">
            <p className="muted">Connecting…</p>
          </div>
        ) : route.page === "history" ? (
          <History source={source} />
        ) : route.page === "run" ? (
          <RunPage key={`${route.db}|${route.run}`} source={source} db={route.db} run={route.run} live={false} />
        ) : (
          <Live source={source} db={route.db} run={route.run} />
        )}
      </main>
    </div>
  );
}
