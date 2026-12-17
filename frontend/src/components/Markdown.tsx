import { useEffect, useId, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

let mermaidReady: Promise<typeof import("mermaid").default> | null = null;
function loadMermaid() {
  if (!mermaidReady) {
    mermaidReady = import("mermaid").then((m) => {
      m.default.initialize({ startOnLoad: false, theme: "neutral", securityLevel: "strict",
        fontFamily: "Archivo Variable, system-ui, sans-serif" });
      return m.default;
    });
  }
  return mermaidReady;
}

function Mermaid({ code }: { code: string }) {
  const id = "m" + useId().replace(/[^a-zA-Z0-9]/g, "");
  const [svg, setSvg] = useState("");
  const [err, setErr] = useState("");
  useEffect(() => {
    let alive = true;
    loadMermaid()
      .then((m) => m.render(id, code))
      .then((r) => { if (alive) setSvg(r.svg); })
      .catch((e) => { if (alive) setErr(String(e?.message || e)); });
    return () => { alive = false; };
  }, [code, id]);
  if (err) return <pre className="code">{code}</pre>;
  return <div className="mermaid" dangerouslySetInnerHTML={{ __html: svg }} />;
}

/**
 * Rendered markdown. `onSelectQuote` lets a reviewer select text and comment on it.
 */
export function Markdown({ text, onSelectQuote }: { text: string; onSelectQuote?: (quote: string) => void }) {
  const ref = useRef<HTMLDivElement>(null);
  const onMouseUp = () => {
    if (!onSelectQuote) return;
    const sel = window.getSelection();
    const q = sel?.toString().trim();
    if (q && ref.current && sel && ref.current.contains(sel.anchorNode)) onSelectQuote(q);
  };
  return (
    <div className="markdown" ref={ref} onMouseUp={onMouseUp}>
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{
          code({ className, children, ...rest }) {
            const lang = /language-(\w+)/.exec(className || "")?.[1];
            const content = String(children).replace(/\n$/, "");
            if (lang === "mermaid") return <Mermaid code={content} />;
            return <code className={className} {...rest}>{children}</code>;
          },
          a({ href, children }) {
            return <a href={href} target="_blank" rel="noreferrer">{children}</a>;
          },
        }}
      >
        {text}
      </ReactMarkdown>
    </div>
  );
}
