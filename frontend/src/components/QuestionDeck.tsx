// A graphical take on Claude Code's AskUserQuestion: one question at a time, tabs by header,
// option tiles with descriptions, a preview pane, multi-select, "Other", keyboard shortcuts and a
// review step. Used for both Claude Code's AskUserQuestion and Workgang's ask_user.
import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { Markdown } from "./Markdown";

export interface QOption { label: string; description?: string; preview?: string }
export interface Q { id: string; question: string; header: string; options: QOption[]; multiSelect: boolean }
type Answer = string | string[];

/** Accept the current format and the original one ({text, options: string[], multi}). */
export function normaliseQuestions(raw: any[]): Q[] {
  return (raw || []).map((q: any, i: number) => ({
    id: String(q.id ?? `q${i + 1}`),
    question: String(q.question ?? q.text ?? ""),
    header: String(q.header || `Question ${i + 1}`),
    options: (q.options || []).map((o: any) => (typeof o === "string" ? { label: o, description: "" } : o)),
    multiSelect: Boolean(q.multiSelect ?? q.multi),
  }));
}

function answered(a: Answer | undefined): boolean {
  return Array.isArray(a) ? a.length > 0 : !!a && a.trim().length > 0;
}

function Countdown({ until }: { until: number }) {
  const [now, setNow] = useState(Date.now() / 1000);
  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => window.clearInterval(id);
  }, []);
  const left = Math.max(0, until - now);
  const m = Math.floor(left / 60);
  const s = Math.floor(left % 60).toString().padStart(2, "0");
  return <>{left > 0 ? `${m}:${s}` : "now"}</>;
}

export function QuestionDeck({ payload, busy, onSubmit }: {
  payload: any;
  busy: boolean;
  onSubmit: (body: { answers: Record<string, Answer>; text: string }) => void;
}) {
  const qs = useMemo(() => normaliseQuestions(payload.questions || []), [payload.questions]);
  const reviewIndex = qs.length;                      // the last "tab" is the review step
  const [step, setStep] = useState(0);
  const [answers, setAnswers] = useState<Record<string, Answer>>({});
  const [other, setOther] = useState<Record<string, string>>({});
  const [focus, setFocus] = useState<Record<string, number>>({});
  const [ownWords, setOwnWords] = useState(false);
  const [text, setText] = useState("");
  const otherRef = useRef<HTMLInputElement>(null);
  const root = useRef<HTMLDivElement>(null);

  const q = qs[step];
  const live = payload.live && payload.live_until > Date.now() / 1000;
  const fromClaudeCode = payload.source === "AskUserQuestion";

  const valueFor = (qq: Q): Answer | undefined => {
    const o = other[qq.id]?.trim();
    const a = answers[qq.id];
    if (qq.multiSelect) {
      const list = Array.isArray(a) ? a : [];
      return o ? [...list, o] : list;
    }
    return o || a;
  };

  const choose = (qq: Q, label: string) => {
    setAnswers((prev) => {
      if (!qq.multiSelect) return { ...prev, [qq.id]: label };
      const cur = Array.isArray(prev[qq.id]) ? (prev[qq.id] as string[]) : [];
      return { ...prev, [qq.id]: cur.includes(label) ? cur.filter((x) => x !== label) : [...cur, label] };
    });
    if (!qq.multiSelect) {
      setOther((p) => ({ ...p, [qq.id]: "" }));
      // single choice: move on after a beat so the selection is visible
      window.setTimeout(() => setStep((s) => (s === qs.indexOf(qq) ? Math.min(s + 1, reviewIndex) : s)), 160);
    }
  };

  const submit = () => {
    const out: Record<string, Answer> = {};
    qs.forEach((qq) => { const v = valueFor(qq); if (v !== undefined && answered(v)) out[qq.id] = v; });
    onSubmit({ answers: ownWords ? {} : out, text });
  };

  const allAnswered = qs.every((qq) => answered(valueFor(qq)));

  const onKey = (e: KeyboardEvent<HTMLDivElement>) => {
    const target = e.target as HTMLElement;
    if (["INPUT", "TEXTAREA"].includes(target.tagName)) {
      if (e.key === "Enter" && target.tagName === "INPUT") { e.preventDefault(); setStep((s) => Math.min(s + 1, reviewIndex)); }
      if (e.key === "Escape") (target as HTMLInputElement).blur();
      return;
    }
    if (e.key === "ArrowRight") { e.preventDefault(); setStep((s) => Math.min(s + 1, reviewIndex)); return; }
    if (e.key === "ArrowLeft") { e.preventDefault(); setStep((s) => Math.max(s - 1, 0)); return; }
    if (e.key === "Enter") {
      e.preventDefault();
      if (step === reviewIndex) { if (!busy) submit(); } else setStep(step + 1);
      return;
    }
    if (!q) return;
    if (/^[1-9]$/.test(e.key)) {
      const i = Number(e.key) - 1;
      if (i < q.options.length) { e.preventDefault(); setFocus((f) => ({ ...f, [q.id]: i })); choose(q, q.options[i].label); }
      else if (i === q.options.length) { e.preventDefault(); otherRef.current?.focus(); }
    }
  };

  const focused = q ? q.options[focus[q.id] ?? 0] : undefined;
  const hasPreviews = q ? q.options.some((o) => o.preview) : false;
  const preview = q && hasPreviews
    ? (q.options.find((o) => o.label === (Array.isArray(answers[q.id]) ? (answers[q.id] as string[]).slice(-1)[0] : answers[q.id]))?.preview
       ?? focused?.preview)
    : undefined;

  return (
    <div className="qdeck" ref={root} tabIndex={-1} onKeyDown={onKey}>
      {live && (
        <div className="qlive" role="status">
          <span className="qlive-lamp" aria-hidden />
          <span>Claude is waiting{fromClaudeCode ? "" : " in its session"}. Answer now and it carries straight on.</span>
          <span className="qlive-time">Parks in <Countdown until={payload.live_until} /></span>
        </div>
      )}
      {payload.context && <div className="qcontext"><Markdown text={payload.context} /></div>}

      {!ownWords && (
        <>
          <div className="qtabs" role="tablist" aria-label="Questions">
            {qs.map((qq, i) => (
              <button key={qq.id} role="tab" aria-selected={i === step} type="button"
                className={`qtab ${i === step ? "on" : ""} ${answered(valueFor(qq)) ? "done" : ""}`}
                onClick={() => setStep(i)}>
                <span className="qtab-mark" aria-hidden>{answered(valueFor(qq)) ? "✓" : i + 1}</span>
                {qq.header}
              </button>
            ))}
            <button role="tab" type="button" aria-selected={step === reviewIndex}
              className={`qtab qtab-review ${step === reviewIndex ? "on" : ""}`} onClick={() => setStep(reviewIndex)}>
              Review
            </button>
          </div>

          {q && (
            <div className={`qbody ${hasPreviews ? "with-preview" : ""}`}>
              <div className="qmain">
                <div className="qtext"><Markdown text={q.question} /></div>
                <p className="qhint">{q.multiSelect ? "Choose any that apply." : "Choose one."}
                  {q.options.length > 0 && <> Keys 1–{Math.min(9, q.options.length + 1)} pick, ← → move between questions.</>}</p>
                <div className="qopts" role={q.multiSelect ? "group" : "radiogroup"} aria-label={q.header}>
                  {q.options.map((o, i) => {
                    const a = answers[q.id];
                    const on = q.multiSelect ? Array.isArray(a) && a.includes(o.label) : a === o.label && !other[q.id];
                    return (
                      <button key={o.label} type="button" role={q.multiSelect ? "checkbox" : "radio"} aria-checked={on}
                        className={`qopt ${on ? "on" : ""}`}
                        onMouseEnter={() => setFocus((f) => ({ ...f, [q.id]: i }))}
                        onFocus={() => setFocus((f) => ({ ...f, [q.id]: i }))}
                        onClick={() => choose(q, o.label)}>
                        <span className="qkey" aria-hidden>{i < 9 ? i + 1 : ""}</span>
                        <span className="qopt-text">
                          <span className="qlabel">{o.label}</span>
                          {o.description && <span className="qdesc">{o.description}</span>}
                        </span>
                        <span className={`qcheck ${q.multiSelect ? "box" : "dot"}`} aria-hidden />
                      </button>
                    );
                  })}
                  <label className={`qopt qother ${other[q.id] ? "on" : ""}`}>
                    <span className="qkey" aria-hidden>{q.options.length < 9 ? q.options.length + 1 : ""}</span>
                    <input ref={otherRef} value={other[q.id] || ""} placeholder={q.options.length ? "Something else…" : "Your answer"}
                      onChange={(e) => {
                        const v = e.target.value;
                        setOther((p) => ({ ...p, [q.id]: v }));
                        if (!q.multiSelect && v) setAnswers((p) => ({ ...p, [q.id]: "" }));
                      }} />
                  </label>
                </div>
              </div>
              {hasPreviews && (
                <aside className="qpreview" aria-label="Preview">
                  <div className="qpreview-label">{focused ? `Preview · ${focused.label}` : "Preview"}</div>
                  {preview ? <Markdown text={preview} /> : <p className="muted">No preview for this option.</p>}
                </aside>
              )}
            </div>
          )}

          {step === reviewIndex && (
            <div className="qreview">
              <dl>
                {qs.map((qq, i) => {
                  const v = valueFor(qq);
                  return (
                    <div key={qq.id} className="qreview-row">
                      <dt><button type="button" className="link" onClick={() => setStep(i)}>{qq.header}</button></dt>
                      <dd>{answered(v) ? (Array.isArray(v) ? v.join(", ") : v) : <span className="warn">Not answered</span>}</dd>
                    </div>
                  );
                })}
              </dl>
              <label className="qnote">Anything to add? <span className="muted">(optional)</span>
                <textarea rows={2} value={text} onChange={(e) => setText(e.target.value)} />
              </label>
            </div>
          )}
        </>
      )}

      {ownWords && (
        <label className="qnote">Your reply. Claude gets this instead of the option answers.
          <textarea rows={4} autoFocus value={text} onChange={(e) => setText(e.target.value)} />
        </label>
      )}

      <div className="qnav">
        {!ownWords && step > 0 && <button type="button" className="quiet" onClick={() => setStep(step - 1)}>Back</button>}
        {!ownWords && step < reviewIndex && (
          <button type="button" className={answered(q ? valueFor(q) : undefined) ? "" : "quiet"} onClick={() => setStep(step + 1)}>
            {step === reviewIndex - 1 ? "Review answers" : "Next"}
          </button>
        )}
        {(ownWords || step === reviewIndex) && (
          <button type="button" disabled={busy || (ownWords ? !text.trim() : false)} onClick={submit}>
            {ownWords ? "Send reply" : allAnswered ? "Send answers" : "Send answers anyway"}
          </button>
        )}
        <button type="button" className="link qown" onClick={() => setOwnWords(!ownWords)}>
          {ownWords ? "Back to the questions" : "Reply in my own words instead"}
        </button>
      </div>
    </div>
  );
}
