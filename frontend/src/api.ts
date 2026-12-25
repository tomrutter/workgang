// Thin fetch wrapper. The link `workgang serve` prints and opens carries a single-use launch code (?launch=),
// which the page trades for a session cookie and this run's control key, then drops from the address bar. The
// key stays in memory only, never in storage: a browser's cookie and storage are files that sessions can read,
// so the cookie alone only reads (security finding H5). An older ?token= link is still traded the same way.

const params = new URLSearchParams(window.location.search);
const urlToken = params.get("token") || "";
const launchCode = params.get("launch") || "";
let key = urlToken;
try { sessionStorage.removeItem("workgang_token"); } catch { /* storage unavailable */ }

/** The control key (or server token) changes need, held in memory; "" after a reload. */
export function token(): string {
  return key;
}

function dropFromUrl() {
  params.delete("token");
  params.delete("launch");
  const q = params.toString();
  window.history.replaceState(null, "", `${window.location.pathname}${q ? `?${q}` : ""}${window.location.hash}`);
}

/** Resolves once a ?launch= or ?token= in the URL has been exchanged for a cookie (or there was none). */
export const tokenExchanged: Promise<void> = launchCode || urlToken
  ? fetch("/api/session", {
    method: "POST",
    headers: { "content-type": "application/json", ...(urlToken ? { "x-workgang-token": urlToken } : {}) },
    body: JSON.stringify(urlToken ? {} : { launch: launchCode }),
  })
    .then(async (r) => {
      dropFromUrl();      // a used launch code is worthless; never leave a token in the address bar
      if (!r.ok) return;
      const j = await r.json().catch(() => ({}));
      if (typeof j.key === "string" && j.key) key = j.key;
    })
    .catch(() => undefined)
  : Promise.resolve();

function headers(json = false): HeadersInit {
  const h: Record<string, string> = {};
  if (json) h["content-type"] = "application/json";
  const t = token();
  if (t) h["x-workgang-token"] = t;
  return h;
}

async function handle<T>(res: Response): Promise<T> {
  if (!res.ok) {
    let msg = `${res.status} ${res.statusText}`;
    try { const j = await res.json(); if (j.error) msg = j.error; } catch { /* not json */ }
    throw new Error(msg);
  }
  const ct = res.headers.get("content-type") || "";
  return (ct.includes("json") ? res.json() : res.text()) as Promise<T>;
}

export const api = {
  get: <T,>(path: string) => fetch(path, { headers: headers() }).then((r) => handle<T>(r)),
  text: (path: string) => fetch(path, { headers: headers() }).then((r) => handle<string>(r)),
  post: <T,>(path: string, body: unknown) =>
    fetch(path, { method: "POST", headers: headers(true), body: JSON.stringify(body) }).then((r) => handle<T>(r)),
  put: <T,>(path: string, body: unknown) =>
    fetch(path, { method: "PUT", headers: headers(true), body: JSON.stringify(body) }).then((r) => handle<T>(r)),
  patch: <T,>(path: string, body: unknown) =>
    fetch(path, { method: "PATCH", headers: headers(true), body: JSON.stringify(body) }).then((r) => handle<T>(r)),
};

export function wsUrl(path: string, extra: Record<string, string | number> = {}): string {
  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  const q = new URLSearchParams();
  const t = token();
  if (t) q.set("token", t);
  for (const [k, v] of Object.entries(extra)) q.set(k, String(v));
  const qs = q.toString();
  return `${proto}//${window.location.host}${path}${qs ? `?${qs}` : ""}`;
}

export function taskAction(id: string, action: string, text = "") {
  return api.post(`/api/tasks/${id}/action`, { action, text });
}
