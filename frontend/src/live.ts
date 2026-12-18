// Live state: a WebSocket stream of engine events, with polling as a fallback.
import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { api, wsUrl } from "./api";
import type { LiveMessage, Snapshot } from "./types";

type Listener = (m: LiveMessage) => void;

class LiveStore {
  snapshot: Snapshot | null = null;
  connected = false;
  error = "";
  private subs = new Set<() => void>();
  private listeners = new Set<Listener>();
  private ws: WebSocket | null = null;
  private refreshTimer: number | undefined;
  private pollTimer: number | undefined;
  private retry = 0;
  private notified = new Set<number>();

  start() {
    this.refresh();
    this.connect();
    this.pollTimer = window.setInterval(() => { if (!this.connected) this.refresh(); }, 3000);
  }

  private connect() {
    try {
      this.ws = new WebSocket(wsUrl("/ws/events"));
    } catch {
      return;
    }
    this.ws.onopen = () => { this.connected = true; this.retry = 0; this.emitChange(); };
    this.ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data) as LiveMessage;
      if (msg.type === "hello") {
        this.snapshot = msg.data as Snapshot;
        this.emitChange();
        return;
      }
      this.listeners.forEach((l) => l(msg));
      if (msg.type === "inbox" && msg.data?.item?.open && !this.notified.has(msg.data.item.id)) {
        this.notified.add(msg.data.item.id);
        notifyBrowser(msg);
      }
      if (msg.type === "task" && this.snapshot) {
        // patch the task in place for instant feedback, then refresh derived data soon after
        const t = msg.data.task;
        const tasks = this.snapshot.tasks.slice();
        const i = tasks.findIndex((x) => x.id === t.id);
        if (i >= 0) tasks[i] = { ...tasks[i], ...t }; else tasks.push(t);
        this.snapshot = { ...this.snapshot, tasks };
        this.emitChange();
      }
      if (["status", "inbox", "settings", "merged", "rate_limit", "proposal", "rollback", "task", "evidence", "waiver"].includes(msg.type)) {
        this.scheduleRefresh();
      }
    };
    this.ws.onclose = () => {
      this.connected = false;
      this.emitChange();
      const delay = Math.min(10000, 500 * 2 ** this.retry++);
      window.setTimeout(() => this.connect(), delay);
    };
  }

  scheduleRefresh(ms = 250) {
    window.clearTimeout(this.refreshTimer);
    this.refreshTimer = window.setTimeout(() => this.refresh(), ms);
  }

  async refresh() {
    try {
      this.snapshot = await api.get<Snapshot>("/api/state");
      this.error = "";
    } catch (e) {
      this.error = String((e as Error).message || e);
    }
    this.emitChange();
  }

  onMessage(l: Listener) {
    this.listeners.add(l);
    return () => { this.listeners.delete(l); };
  }

  subscribe = (fn: () => void) => {
    this.subs.add(fn);
    return () => { this.subs.delete(fn); };
  };

  private version = 0;
  getVersion = () => this.version;

  private emitChange() {
    this.version++;
    this.subs.forEach((f) => f());
  }

  stop() {
    window.clearInterval(this.pollTimer);
    this.ws?.close();
  }
}

export const live = new LiveStore();

const NOTIFY_KEY = "workgang_browser_notify";
export function browserNotifications(): boolean {
  try { return localStorage.getItem(NOTIFY_KEY) === "1"; } catch { return false; }
}
export function setBrowserNotifications(on: boolean) {
  try { localStorage.setItem(NOTIFY_KEY, on ? "1" : "0"); } catch { /* storage unavailable */ }
}
const NOTIFY_TEXT: Record<string, string> = {
  question: "has a question", review: "wants a review", permission: "needs a permission",
  external: "waits for outside data", error: "needs attention",
};
function notifyBrowser(m: LiveMessage) {
  if (!browserNotifications() || typeof Notification === "undefined" || Notification.permission !== "granted") return;
  if (document.visibilityState === "visible" && document.hasFocus()) return;
  const item = m.data.item;
  const n = new Notification(`${m.task_id} ${NOTIFY_TEXT[item.type] ?? item.type}`, { tag: `wg-${item.id}` });
  n.onclick = () => { window.focus(); window.location.hash = "#/inbox"; n.close(); };
}

export function useLive() {
  useSyncExternalStore(live.subscribe, live.getVersion);
  return { snapshot: live.snapshot, connected: live.connected, error: live.error };
}

/** Run `fn` for every live message matching `filter`. */
export function useLiveMessages(fn: (m: LiveMessage) => void, deps: unknown[] = []) {
  const ref = useRef(fn);
  ref.current = fn;
  useEffect(() => live.onMessage((m) => ref.current(m)), deps);
}

/** Re-render every `ms` (for relative times). */
export function useTick(ms = 30000) {
  const [, set] = useState(0);
  useEffect(() => {
    const id = window.setInterval(() => set((x) => x + 1), ms);
    return () => window.clearInterval(id);
  }, [ms]);
}
