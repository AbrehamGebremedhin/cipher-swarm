import { useEffect, useState } from "react";
import { RunSession } from "../engine/session";
import type { Source } from "../engine/source";
import { RunView } from "../components/RunView";

export function RunPage({ source, db, run, live }: { source: Source; db: string; run: string; live: boolean }) {
  const [session, setSession] = useState<RunSession | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let s: RunSession | null = null;
    let alive = true;
    setSession(null);
    setError(null);
    RunSession.open(source, db, run, live).then(
      (x) => {
        if (!alive) return;
        s = x;
        x.start();
        setSession(x);
      },
      (e) => alive && setError(String((e as Error).message ?? e)),
    );
    return () => {
      alive = false;
      s?.stop();
    };
  }, [source, db, run, live]);

  if (error)
    return (
      <div className="empty">
        <div className="box">
          <h2>Could not open run {run}</h2>
          <p className="error">{error}</p>
          <a className="btn" href="#/history">
            Back to History
          </a>
        </div>
      </div>
    );
  if (!session)
    return (
      <div className="empty">
        <p className="muted">Loading {run}…</p>
      </div>
    );
  return <RunView session={session} />;
}
