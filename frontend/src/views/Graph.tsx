import { useMemo, useState } from "react";
import { Background, Controls, MarkerType, Position, ReactFlow, type Edge, type Node } from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import dagre from "@dagrejs/dagre";
import type { Snapshot, Task } from "../types";
import { KindTag, StatusMark, go } from "../components/bits";

const W = 230;
const H = 78;

function layout(tasks: Task[]): { nodes: Node[]; edges: Edge[] } {
  const g = new dagre.graphlib.Graph();
  g.setGraph({ rankdir: "LR", nodesep: 26, ranksep: 70 });
  g.setDefaultEdgeLabel(() => ({}));
  const ids = new Set(tasks.map((t) => t.id));
  tasks.forEach((t) => g.setNode(t.id, { width: W, height: H }));
  tasks.forEach((t) => t.depends_on.forEach((d) => ids.has(d) && g.setEdge(d, t.id)));
  dagre.layout(g);
  const crit = criticalPath(tasks);
  const nodes: Node[] = tasks.map((t) => {
    const p = g.node(t.id);
    const critical = crit.has(t.id);
    return {
      id: t.id,
      position: { x: p.x - W / 2, y: p.y - H / 2 },
      data: { label: <NodeCard t={t} /> },
      className: `gnode edge-${t.status}${critical ? " critical" : ""}`,
      style: { width: W, height: H },
      draggable: false,
      sourcePosition: Position.Right,
      targetPosition: Position.Left,
    };
  });
  const byId = new Map(tasks.map((t) => [t.id, t]));
  const edges: Edge[] = [];
  tasks.forEach((t) => t.depends_on.forEach((d) => {
    if (!ids.has(d)) return;
    const done = byId.get(d)?.status === "done";
    edges.push({ id: `${d}-${t.id}`, source: d, target: t.id, animated: t.status === "running",
      markerEnd: { type: MarkerType.ArrowClosed }, className: done ? "e-done" : "e-open" });
  }));
  return { nodes, edges };
}

const FINISHED = ["done", "rejected", "cancelled"];

/** Follow the longest chain of unfinished work: start at the task with the largest remaining
 *  critical-path length, then repeatedly step to the dependant that carries the rest of it. */
function criticalPath(tasks: Task[]): Set<string> {
  const open = tasks.filter((t) => !FINISHED.includes(t.status));
  const out = new Set<string>();
  if (!open.length) return out;
  let cur: Task | undefined = open.reduce((a, b) => ((b.critical_path ?? 0) > (a.critical_path ?? 0) ? b : a));
  while (cur) {
    out.add(cur.id);
    const id: string = cur.id;
    const kids = open.filter((t) => t.depends_on.includes(id));
    cur = kids.length ? kids.reduce((a, b) => ((b.critical_path ?? 0) > (a.critical_path ?? 0) ? b : a)) : undefined;
  }
  return out.size > 1 ? out : new Set();
}

function NodeCard({ t }: { t: Task }) {
  return (
    <div className="nodecard">
      <div className="ticket-top"><span className="ticket-id">{t.id}</span><KindTag kind={t.kind} /></div>
      <div className="node-title" title={t.title}>{t.title}</div>
      <StatusMark status={t.status} />
    </div>
  );
}

export function Graph({ snap }: { snap: Snapshot }) {
  const [planId, setPlanId] = useState<string>("all");
  const [hideFinished, setHideFinished] = useState(false);
  const tasks = useMemo(() => snap.tasks.filter((t) =>
    (planId === "all" || t.plan_id === planId) && !(hideFinished && ["rejected", "cancelled"].includes(t.status))),
  [snap.tasks, planId, hideFinished]);
  const { nodes, edges } = useMemo(() => layout(tasks), [tasks]);
  return (
    <div className="graph">
      <div className="row wrap graph-bar">
        <h2>Task graph</h2>
        <label>Plan <select value={planId} onChange={(e) => setPlanId(e.target.value)}>
          <option value="all">All plans</option>
          {snap.plans.map((p) => <option key={p.id} value={p.id}>{p.id} · {p.title}</option>)}
        </select></label>
        <label className="check"><input type="checkbox" checked={hideFinished} onChange={(e) => setHideFinished(e.target.checked)} />Hide rejected</label>
        <span className="muted">The heavy outline marks the critical path: the longest chain of remaining work.</span>
      </div>
      {tasks.length === 0 ? <p className="empty">No tasks to draw yet.</p> : (
        <div className="flow">
          <ReactFlow nodes={nodes} edges={edges} fitView minZoom={0.2} nodesConnectable={false}
            onNodeClick={(_, n) => go(`task/${n.id}`)} proOptions={{ hideAttribution: true }}>
            <Background gap={24} size={1} color="#C9D1CB" />
            <Controls showInteractive={false} />
          </ReactFlow>
        </div>
      )}
    </div>
  );
}
