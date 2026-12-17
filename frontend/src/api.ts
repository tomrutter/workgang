// Thin fetch wrapper. A token in the page URL (?token=) is remembered for API and WebSocket calls.

const params = new URLSearchParams(window.location.search);
const urlToken = params.get("token");
if (urlToken) {
  try { sessionStorage.setItem("workgang_token", urlToken); } catch { /* storage unavailable */ }
}

export function token(): string {
  try { return urlToken || sessionStorage.getItem("workgang_token") || ""; } catch { return urlToken || ""; }
}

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
