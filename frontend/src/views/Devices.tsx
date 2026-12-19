import { useEffect, useState } from "react";
import { api } from "../api";
import { ago } from "../components/bits";

interface Device {
  id: string; kind: "paired" | "browser"; name: string; user_agent: string;
  created_at: number; last_seen: number; last_address: string; revoked_at: number | null;
}
interface DevicesData { current: string; desktop: boolean; devices: Device[]; lockouts: { address: string; at: number; until: number }[] }
interface Pairing { url: string; short: string; expires_at: number; qr_svg: string; pair_page: string; reachable: boolean }

/** Settings → Pair a phone, and the signed-in devices with revocation (T107, T108). */
export function Devices() {
  const [d, setD] = useState<DevicesData | null>(null);
  const [pairing, setPairing] = useState<Pairing | null>(null);
  const [err, setErr] = useState("");
  const [, tick] = useState(0);
  const load = () => api.get<DevicesData>("/api/devices").then(setD).catch((e) => setErr(String(e.message)));
  useEffect(() => { load(); }, []);
  useEffect(() => {
    if (!pairing) return;
    const id = setInterval(() => { tick((x) => x + 1); if (Date.now() / 1000 > pairing.expires_at) setPairing(null); }, 1000);
    return () => clearInterval(id);
  }, [pairing]);
  const run = async (f: () => Promise<unknown>) => {
    setErr("");
    try { await f(); load(); } catch (e) { setErr(String((e as Error).message)); }
  };
  if (!d) return <section><h3>Devices</h3>{err ? <p className="error-text">{err}</p> : <p className="muted">Loading…</p>}</section>;
  const left = pairing ? Math.max(0, Math.round(pairing.expires_at - Date.now() / 1000)) : 0;
  const others = d.devices.filter((x) => x.id !== d.current);
  return (
    <section className="devices">
      <h3>Phones and other devices</h3>
      {d.desktop ? (
        pairing ? (
          <div className="pairing">
            {!pairing.reachable && <p className="warn">Workgang only listens on this computer, so a phone can't reach this address.
              Restart it with <code>workgang serve --lan</code> on your home WiFi.</p>}
            {pairing.qr_svg && <div className="qr" aria-label="Pairing QR code" dangerouslySetInnerHTML={{ __html: pairing.qr_svg }} />}
            <div>
              <p>Scan this with your phone's camera, or open <a href={pairing.pair_page}>{pairing.pair_page}</a> on the phone and type</p>
              <p className="pair-code">{pairing.short}</p>
              <p className="muted">Works once, for {Math.floor(left / 60)}:{String(left % 60).padStart(2, "0")} more. The phone must be on a network that can reach this computer.</p>
              <button className="quiet" onClick={() => setPairing(null)}>Done</button>
            </div>
          </div>
        ) : (
          <p><button onClick={() => run(() => api.post<Pairing>("/api/pairing", {}).then(setPairing))}>Pair a phone</button>{" "}
            <span className="muted">Shows a QR code that signs a phone in. Nothing secret goes in the phone's address bar.</span></p>
        )
      ) : <p className="muted">Pairing a new device is done on the computer running Workgang.</p>}
      {d.lockouts.length > 0 && (
        <p className="warn">Pairing locked for {d.lockouts.map((l) => `${l.address} (${ago(l.at)})`).join(", ")} after too many wrong codes.</p>
      )}
      {d.devices.length === 0 ? <p className="muted">No devices are signed in.</p> : (
        <div className="table-wrap">
          <table className="table">
            <thead><tr><th>Device</th><th>Last seen</th><th>Address</th><th /></tr></thead>
            <tbody>{d.devices.map((x) => (
              <tr key={x.id}>
                <td>{x.name}{x.id === d.current && <span className="muted"> (this device)</span>}
                  <div className="muted small">{x.kind === "paired" ? "paired" : "browser on this computer"}, signed in {ago(x.created_at)}</div></td>
                <td>{ago(x.last_seen)}</td>
                <td><code>{x.last_address}</code></td>
                <td>{(d.desktop || x.id === d.current) && (
                  <button className="danger" onClick={() => (x.id !== d.current || confirm("Sign this device out?")) &&
                    run(() => api.post(`/api/devices/${x.id}/revoke`, {}))}>Sign out</button>)}</td>
              </tr>
            ))}</tbody>
          </table>
        </div>
      )}
      {d.desktop && others.length > 0 && (
        <p><button className="quiet" onClick={() => confirm(`Sign out ${others.length} other device${others.length === 1 ? "" : "s"}?`) &&
          run(() => api.post("/api/devices/revoke_others", {}))}>Sign out everywhere else</button></p>
      )}
      {err && <p className="error-text">{err}</p>}
    </section>
  );
}
