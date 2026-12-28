import { useEffect, useState } from "react";
import { api } from "./api";
import { live, useLive } from "./live";
import type { Mode, Snapshot } from "./types";
import { money, useNarrow, useRoute } from "./components/bits";
import { Cost } from "./components/Cost";
import { Board } from "./views/Board";
import { Inbox } from "./views/Inbox";
import { TaskView } from "./views/TaskView";
import { Graph } from "./views/Graph";
import { Docs } from "./views/Docs";
import { Settings } from "./views/Settings";
import { Ledger } from "./views/Ledger";
import { Permissions } from "./views/Permissions";

const MODES: { id: Mode; label: string; help: string }[] = [
  { id: "attended", label: "Attended", help: "Tasks that need you go first; builds keep running alongside" },
  { id: "unattended", label: "Unattended", help: "Only builds and planning run; anything needing you waits in the inbox" },
  { id: "paused", label: "Paused", help: "Nothing new starts; running sessions finish" },
];

function ModeSwitch({ snap }: { snap: Snapshot }) {
  const set = (mode: Mode) => api.put("/api/settings", { mode }).then(() => live.scheduleRefresh(0));
  const current = MODES.find((m) => m.id === snap.mode);
  return (
    <div className="modeswitch">
      <div className={`switch at-${snap.mode}`} role="radiogroup" aria-label="Scheduling mode">
        {MODES.map((m) => (
          <button key={m.id} role="radio" aria-checked={snap.mode === m.id} title={m.help}
            className={snap.mode === m.id ? "on" : ""} onClick={() => set(m.id)}>
            {m.label}
          </button>
        ))}
        <span className="thumb" aria-hidden />
      </div>
      <span className="mode-help">{current?.help}</span>
    </div>
  );
}

function Parallel({ snap }: { snap: Snapshot }) {
  const set = (n: number) => api.put("/api/settings", { max_parallel: Math.max(0, Math.min(12, n)) }).then(() => live.scheduleRefresh(0));
  return (
    <div className="parallel" aria-label="Parallel sessions">
      <span className="par-label">Sessions</span>
      <button className="step" onClick={() => set(snap.max_parallel - 1)} aria-label="Fewer sessions">−</button>
      <span className="par-val"><strong>{snap.running.length}</strong>/{snap.max_parallel}</span>
      <button className="step" onClick={() => set(snap.max_parallel + 1)} aria-label="More sessions">+</button>
    </div>
  );
}

export function App() {
  const { snapshot: snap, connected, error } = useLive();
  const route = useRoute();
  const narrow = useNarrow();
  useEffect(() => { live.start(); return () => live.stop(); }, []);
  const [, force] = useState(0);
  useEffect(() => { const id = setInterval(() => force((x) => x + 1), 30000); return () => clearInterval(id); }, []);

  useEffect(() => {
    const n = snap?.inbox_count ?? 0;
    document.title = n ? `(${n}) Workgang` : "Workgang";
  }, [snap?.inbox_count]);

  if (!snap && error === "unauthorised") return <SignIn />;
  if (!snap) {
    return <div className="boot">{error ? <p className="error-text">Can't reach Workgang: {error}</p> : <p className="muted">Connecting to Workgang…</p>}</div>;
  }
  const [view = "board", a, b] = route;
  const repoName = snap.repo.split(/[\\/]/).pop();
  const nav: { id: string; label: string; badge?: number }[] = [
    { id: "board", label: "Board" },
    { id: "inbox", label: "Inbox", badge: snap.inbox_count },
    { id: "graph", label: "Graph" },
    { id: "ledger", label: "Ledger" },
    { id: "docs", label: "Docs" },
    { id: "permissions", label: "Permissions" },
    { id: "settings", label: "Settings" },
  ];

  return (
    <div className="app">
      <header className="topbar">
        <a href="#/board" className="brand"><span className="brand-mark" aria-hidden />Workgang</a>
        <span className="repo" title={snap.repo}>{repoName}</span>
        <ModeSwitch snap={snap} />
        {!narrow && <Parallel snap={snap} />}
        {snap.caps && (snap.caps.max_usd > 0 || snap.caps.max_tasks > 0) ? (
          <a href="#/ledger/spending" className={`capstatus ${snap.caps.reached ? "reached" : ""}`} title={snap.caps.reached || "Caps for this mode, since the last reset"}>
            {snap.caps.max_usd > 0 && <span>{money(snap.caps.used_usd)} / {money(snap.caps.max_usd)}</span>}
            {snap.caps.max_tasks > 0 && <span>{snap.caps.used_tasks}/{snap.caps.max_tasks} tasks</span>}
          </a>
        ) : <span className="spend"><Cost usd={snap.spend_today} label={snap.spend_today_label} note="Spend today" /> today</span>}
        <span className={`conn ${connected ? "ok" : ""}`} title={connected ? "Live" : "Reconnecting; polling every 3 s"}>{connected ? "Live" : "Polling"}</span>
      </header>
      {(snap.capacity && snap.capacity !== "at max parallel sessions" && snap.capacity !== "paused") && <div className="banner">Not starting new sessions: {snap.capacity}.</div>}
      {snap.warnings.map((w) => <div key={w} className="banner">{w}</div>)}
      <div className="body">
        <nav className="sidenav">
          {nav.map((n) => (
            <a key={n.id} href={`#/${n.id}`} className={view === n.id ? "on" : ""}>
              {n.label}{n.badge ? <span className="badge">{n.badge}</span> : null}
            </a>
          ))}
        </nav>
        <main className="main">
          {view === "more" && <More nav={nav.filter((n) => !PHONE_TABS.includes(n.id))} />}
          {view === "board" && <Board snap={snap} />}
          {view === "inbox" && <Inbox itemId={a ? Number(a) : undefined} />}
          {view === "task" && a && <TaskView id={a} tab={b} />}
          {view === "graph" && <Graph snap={snap} />}
          {view === "docs" && <Docs path={a ? decodeURIComponent(a) : undefined} />}
          {view === "ledger" && <Ledger tab={a} />}
          {view === "permissions" && <Permissions snap={snap} tab={a} task={b} />}
          {view === "settings" && <Settings snap={snap} />}
        </main>
      </div>
      <nav className="phonenav" aria-label="Main">
        {[...nav.filter((n) => PHONE_TABS.includes(n.id)), { id: "more", label: "More" }].map((n) => {
          const on = n.id === "more" ? view === "more" || nav.some((x) => x.id === view && !PHONE_TABS.includes(x.id)) : view === n.id;
          return (
            <a key={n.id} href={`#/${n.id}`} className={on ? "on" : ""} aria-current={on ? "page" : undefined}>
              {n.label}{"badge" in n && n.badge ? <span className="badge">{n.badge}</span> : null}
            </a>
          );
        })}
      </nav>
    </div>
  );
}

/** A device that isn't signed in: pair it from the computer running Workgang (T107). */
function SignIn() {
  return (
    <div className="boot">
      <div className="signin">
        <h2>Sign in to Workgang</h2>
        <p>This device isn't signed in. On the computer running Workgang, open <strong>Settings → Pair a phone</strong> and
          scan the QR code with this device, or type the code it shows.</p>
        <a className="button" href="/pair">Type a pairing code</a>
        <p className="muted small">Scripts can still use the access token in an <code>X-Workgang-Token</code> header.</p>
      </div>
    </div>
  );
}

/** The views a phone's bottom bar shows directly; the rest are under More. */
const PHONE_TABS = ["inbox", "board", "ledger"];

function More({ nav }: { nav: { id: string; label: string }[] }) {
  return (
    <div className="more">
      <h2>More</h2>
      <ul>{nav.map((n) => <li key={n.id}><a href={`#/${n.id}`}>{n.label}</a></li>)}</ul>
    </div>
  );
}
