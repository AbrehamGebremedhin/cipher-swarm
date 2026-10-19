// Where run data comes from: the live server (ui/serve.py, HTTP + SSE) or a static export (History replay only).
// The app talks to the Source interface and never to fetch directly.

import type { Calibration, Delta, Forecasts, Listing, Report, Snapshot, TaskDetail } from "./types";

export interface StreamHandle {
  close(): void;
}

export interface StreamCallbacks {
  onDelta(d: Delta): void;
  onEnd(): void;
  onStatus?(s: "open" | "reconnecting"): void;
}

export interface Source {
  readonly kind: "api" | "static";
  runs(): Promise<Listing>;
  run(db: string, run: string): Promise<Snapshot>;
  stream(db: string, run: string, snap: { cursor: Snapshot["cursor"]; kinds: string[]; workers: string[] }, cb: StreamCallbacks): StreamHandle;
  task(db: string, run: string, id: number): Promise<TaskDetail>;
  report(db: string, run: string): Promise<Report>;
  forecasts(db: string, run: string): Promise<Forecasts>;
  calibration(scores?: string | null): Promise<Calibration>;
}

async function getJSON<T>(url: string): Promise<T> {
  const r = await fetch(url, { cache: "no-store" });
  if (!r.ok) {
    let msg = `${r.status} ${r.statusText}`;
    try {
      msg = (await r.json()).error ?? msg;
    } catch {
      /* not json */
    }
    throw new Error(msg);
  }
  return r.json() as Promise<T>;
}

const q = (o: Record<string, string | number>) => new URLSearchParams(Object.entries(o).map(([k, v]) => [k, String(v)])).toString();

export class ApiSource implements Source {
  readonly kind = "api" as const;
  constructor(private base = "api/") {}

  runs() {
    return getJSON<Listing>(`${this.base}runs`);
  }
  run(db: string, run: string) {
    return getJSON<Snapshot>(`${this.base}run?${q({ db, run })}`);
  }
  task(db: string, run: string, id: number) {
    return getJSON<TaskDetail>(`${this.base}task?${q({ db, run, id })}`);
  }
  report(db: string, run: string) {
    return getJSON<Report>(`${this.base}report?${q({ db, run })}`);
  }
  forecasts(db: string, run: string) {
    return getJSON<Forecasts>(`${this.base}forecasts?${q({ db, run })}`);
  }
  calibration(scores?: string | null) {
    return getJSON<Calibration>(`${this.base}calibration${scores ? `?${q({ scores })}` : ""}`);
  }

  stream(db: string, run: string, snap: { cursor: Snapshot["cursor"]; kinds: string[]; workers: string[] }, cb: StreamCallbacks): StreamHandle {
    // EventSource reconnects by itself and sends Last-Event-ID ("seq:task:anchor"), which the server prefers
    // over the query string, so a dropped connection resumes exactly where it stopped.
    const url = `${this.base}stream?${q({
      db, run, after: snap.cursor.seq, tasks_after: snap.cursor.task, anchors_after: snap.cursor.anchor,
      kinds: snap.kinds.join(","), workers: snap.workers.join(","),
    })}`;
    const es = new EventSource(url);
    let ended = false;
    es.addEventListener("open", () => cb.onStatus?.("open"));
    es.addEventListener("error", () => {
      if (!ended) cb.onStatus?.("reconnecting");
    });
    es.addEventListener("delta", (ev) => cb.onDelta(JSON.parse((ev as MessageEvent).data)));
    es.addEventListener("end", () => {
      ended = true;
      es.close();
      cb.onEnd();
    });
    return { close: () => es.close() };
  }
}

/** Reads the files `python ui/serve.py export` writes. Finished runs only, so streams end at once. */
export class StaticSource implements Source {
  readonly kind = "static" as const;
  private listing: Promise<Listing> | null = null;
  private tasks = new Map<string, Promise<Record<string, TaskDetail>>>();

  constructor(private base = "data/") {}

  runs() {
    this.listing ??= getJSON<Listing>(`${this.base}runs.json`);
    return this.listing;
  }
  private async dir(db: string, run: string): Promise<string> {
    const r = (await this.runs()).runs.find((x) => x.db === db && x.run_id === run);
    if (!r?.static) throw new Error(`run ${run} is not in this export`);
    return `${this.base}${r.static}/`;
  }
  async run(db: string, run: string) {
    return getJSON<Snapshot>(`${await this.dir(db, run)}run.json`);
  }
  async task(db: string, run: string, id: number) {
    const key = `${db}|${run}`;
    if (!this.tasks.has(key)) this.tasks.set(key, this.dir(db, run).then((d) => getJSON<Record<string, TaskDetail>>(`${d}tasks.json`)));
    const all = await this.tasks.get(key)!;
    const t = all[String(id)];
    if (!t) throw new Error(`no task ${id}`);
    return t;
  }
  async report(db: string, run: string) {
    return getJSON<Report>(`${await this.dir(db, run)}report.json`);
  }
  async forecasts(db: string, run: string) {
    return getJSON<Forecasts>(`${await this.dir(db, run)}forecasts.json`);
  }
  calibration() {
    return getJSON<Calibration>(`${this.base}calibration.json`);
  }
  stream(_db: string, _run: string, _snap: unknown, cb: StreamCallbacks): StreamHandle {
    queueMicrotask(cb.onEnd);
    return { close() {} };
  }
}

/** The live server when one answers, otherwise the static export next to the page. */
export async function detectSource(): Promise<Source> {
  // a static build says so (<meta name="swarm-ui-source" content="static">), so it does not probe for a server
  if (document.querySelector('meta[name="swarm-ui-source"]')?.getAttribute("content") === "static") return new StaticSource();
  try {
    const r = await fetch("api/runs", { cache: "no-store" });
    if (r.ok && (r.headers.get("content-type") ?? "").includes("application/json")) return new ApiSource();
  } catch {
    /* no server */
  }
  return new StaticSource();
}
