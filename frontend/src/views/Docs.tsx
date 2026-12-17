import { useEffect, useMemo, useState } from "react";
import { api } from "../api";
import { useLiveMessages } from "../live";
import { Markdown } from "../components/Markdown";
import { go } from "../components/bits";

const PINNED = [".workgang/STATUS.md", ".workgang/context/decisions.md", ".workgang/context/global.md"];

export function Docs({ path }: { path?: string }) {
  const [files, setFiles] = useState<string[]>([]);
  const [text, setText] = useState<string>("");
  const [filter, setFilter] = useState("");
  const current = path || PINNED[0];
  const load = () => api.get<string[]>("/api/docs").then(setFiles).catch(() => setFiles([]));
  useEffect(() => { load(); }, []);
  useEffect(() => {
    api.text(`/api/docs/file?path=${encodeURIComponent(current)}`).then(setText)
      .catch(() => setText(`_${current} doesn't exist yet._`));
  }, [current]);
  useLiveMessages((m) => { if (m.type === "merged" || m.type === "status") load(); });

  const groups = useMemo(() => {
    const out = new Map<string, string[]>();
    files.filter((f) => !filter || f.toLowerCase().includes(filter.toLowerCase())).forEach((f) => {
      const dir = f.includes("/") ? f.slice(0, f.lastIndexOf("/")) : "(repo root)";
      out.set(dir, [...(out.get(dir) || []), f]);
    });
    return [...out.entries()];
  }, [files, filter]);

  return (
    <div className="docs">
      <aside className="doc-tree">
        <input placeholder="Filter files" value={filter} onChange={(e) => setFilter(e.target.value)} />
        <ul className="pinned">
          {PINNED.map((p) => (
            <li key={p}><a className={p === current ? "on" : ""} href={`#/docs/${encodeURIComponent(p)}`}>
              {p === PINNED[0] ? "Status" : p === PINNED[1] ? "Decision log" : "Project context"}</a></li>
          ))}
        </ul>
        {groups.map(([dir, fs]) => (
          <div key={dir} className="dir">
            <div className="dir-name">{dir}</div>
            <ul>{fs.map((f) => (
              <li key={f}><a className={f === current ? "on" : ""} href={`#/docs/${encodeURIComponent(f)}`}>{f.split("/").pop()}</a></li>
            ))}</ul>
          </div>
        ))}
      </aside>
      <article className="doc-body">
        <div className="doc-path">{current}</div>
        <Markdown text={text.replace(/^---\n[\s\S]*?\n---\n/, (fm) => "```yaml\n" + fm.replace(/^---\n|---\n$/g, "") + "```\n")} />
        {current.startsWith(".workgang/plans/") && current.includes("/tasks/") && (
          <p><button className="quiet" onClick={() => go(`task/${current.split("/").pop()!.replace(".md", "")}`)}>Open this task</button></p>
        )}
      </article>
    </div>
  );
}
