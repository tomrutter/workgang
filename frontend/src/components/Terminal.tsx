import { useEffect, useRef, useState } from "react";
import { Terminal as XTerm } from "@xterm/xterm";
import { FitAddon } from "@xterm/addon-fit";
import "@xterm/xterm/css/xterm.css";
import { wsUrl } from "../api";

/** Interactive terminal running `claude --resume <session>` in the task's worktree. */
export function Terminal({ taskId, onExit }: { taskId: string; onExit: () => void }) {
  const host = useRef<HTMLDivElement>(null);
  const [state, setState] = useState("Connecting…");

  useEffect(() => {
    if (!host.current) return;
    const term = new XTerm({
      fontFamily: "Cascadia Mono, Consolas, Menlo, monospace",
      fontSize: 13,
      cursorBlink: true,
      theme: { background: "#1D2B36", foreground: "#E6ECE7", cursor: "#E0A100", selectionBackground: "#3A5566" },
    });
    const fit = new FitAddon();
    term.loadAddon(fit);
    term.open(host.current);
    fit.fit();
    const ws = new WebSocket(wsUrl(`/ws/term/${taskId}`, { cols: term.cols, rows: term.rows }));
    ws.binaryType = "arraybuffer";
    const dec = new TextDecoder();
    ws.onmessage = (ev) => {
      if (typeof ev.data === "string") {
        const m = JSON.parse(ev.data);
        if (m.type === "started") setState(`${m.argv.join(" ")} — in ${m.cwd}`);
        if (m.type === "error") { setState(m.text); term.writeln(`\r\n${m.text}`); }
        if (m.type === "exit") { setState("Session ended"); onExit(); }
        return;
      }
      term.write(dec.decode(new Uint8Array(ev.data), { stream: true }));
    };
    ws.onclose = () => setState((s) => (s.startsWith("Session ended") ? s : "Disconnected"));
    const sub = term.onData((d) => ws.readyState === 1 && ws.send(JSON.stringify({ type: "input", data: d })));
    const ro = new ResizeObserver(() => {
      fit.fit();
      if (ws.readyState === 1) ws.send(JSON.stringify({ type: "resize", cols: term.cols, rows: term.rows }));
    });
    ro.observe(host.current);
    term.focus();
    return () => {
      ro.disconnect();
      sub.dispose();
      if (ws.readyState === 1) ws.send(JSON.stringify({ type: "close" }));
      ws.close();
      term.dispose();
    };
  }, [taskId]);

  return (
    <div className="terminal-wrap">
      <div className="terminal-state">{state}</div>
      <div className="terminal" ref={host} />
    </div>
  );
}
