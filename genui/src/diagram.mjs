import React, { useLayoutEffect, useRef, useState } from 'react';
import { defineComponent } from '@openuidev/react-lang';
import { z } from 'zod/v4';
/* Diagrams team agents draw in chat: boxes and arrows for an architecture or data flow, and an indented
   tree for a hierarchy (entities, folders, an org chart). They show what the program says and nothing else. */
const h = React.createElement;
const own = item => (item && typeof item === 'object' && 'props' in item ? item.props : item) || {};
const list = value => (Array.isArray(value) ? value : []).map(own).filter(Boolean);
const tone = z.enum(['neutral', 'info', 'success', 'warning', 'danger']);

export const DiagramNode = defineComponent({
  name: 'DiagramNode',
  description: 'One box of a Diagram: a unique id, a short label, optional one-line detail and a tone.',
  props: z.object({ id: z.string(), label: z.string(), detail: z.string().optional(), tone: tone.optional() }),
  component: () => null,
});
export const DiagramEdge = defineComponent({
  name: 'DiagramEdge',
  description: 'An arrow of a Diagram from one node id to another, with an optional short label.',
  props: z.object({ from: z.string(), to: z.string(), label: z.string().optional() }),
  component: () => null,
});

// Each node's column is its longest path from a starting node, so arrows run one way.
function ranks(nodes, edges) {
  const rank = Object.fromEntries(nodes.map(n => [n.id, 0]));
  for (let pass = 0; pass < nodes.length; pass++) {
    let moved = false;
    for (const e of edges) if (e.from in rank && e.to in rank && e.from !== e.to && rank[e.to] < rank[e.from] + 1 && rank[e.from] + 1 < nodes.length) { rank[e.to] = rank[e.from] + 1; moved = true; }
    if (!moved) break;
  }
  const cols = [];
  for (const n of nodes) (cols[rank[n.id]] ||= []).push(n);
  return cols.filter(Boolean);
}

// Arrow labels: 11px, cut at LABEL_MAX characters (the whole label stays in the tooltip).
const LABEL_MAX = 28;
const short = text => (text.length > LABEL_MAX ? text.slice(0, LABEL_MAX - 1).trimEnd() + '…' : text);
let pen;
const textWidth = text => {
  pen ||= document.createElement('canvas').getContext('2d');
  pen.font = `11px ${getComputedStyle(document.body).fontFamily}`;
  return Math.ceil(pen.measureText(text).width);
};

// Where each label goes, so labels never sit on a box or on each other: beside the end of the arrow where fewer
// arrows meet (by the source when several arrows come into one box, by the target when one box sends several),
// in a gap made wide enough for the longest label; then any two that still touch are moved apart.
function placeLabels(lines, down) {
  const into = {}, outOf = {};
  for (const l of lines) { into[l.to] = (into[l.to] || 0) + 1; outOf[l.from] = (outOf[l.from] || 0) + 1; }
  const placed = [];
  for (const l of lines) {
    if (!l.label) continue;
    const width = textWidth(l.label), atSource = into[l.to] > 1 && outOf[l.from] <= into[l.to], atTarget = !atSource && outOf[l.from] > 1;
    let x, y, anchor;
    if (down) { anchor = 'start'; x = (atSource ? l.x1 : atTarget ? l.x2 : (l.x1 + l.x2) / 2) + 6; y = atSource ? l.y1 + 15 : atTarget ? l.y2 - 8 : (l.y1 + l.y2) / 2 + 4; }
    else if (atSource) { anchor = 'start'; x = l.x1 + 8; y = l.y1 - 6; }
    else if (atTarget) { anchor = 'end'; x = l.x2 - 12; y = l.y2 - 6; }
    else { anchor = 'middle'; x = (l.x1 + l.x2) / 2; y = (l.y1 + l.y2) / 2 - 6; }
    const left = anchor === 'start' ? x : anchor === 'end' ? x - width : x - width / 2;
    placed.push({ ...l, x, y, anchor, left, width });
  }
  placed.sort((a, b) => a.y - b.y);
  for (let i = 0; i < placed.length; i++) {
    const a = placed[i];
    for (let tries = 0; tries < 6; tries++) {
      const hit = placed.slice(0, i).some(b => a.left < b.left + b.width + 4 && b.left < a.left + a.width + 4 && Math.abs(a.y - b.y) < 13);
      if (!hit) break;
      a.y += 13;
    }
  }
  return placed;
}

function DiagramView({ props }) {
  const nodes = list(props.nodes).filter(n => n.id), edges = list(props.edges);
  const labels = edges.map(e => (e.label ? short(String(e.label)) : ''));
  // The gap between columns fits the longest arrow label, with room for the curve on either side.
  const across = Math.min(260, Math.max(48, ...labels.map(t => (t ? textWidth(t) + 64 : 0))));
  const wrap = useRef(null), need = useRef(0);
  const [lines, setLines] = useState({ paths: [], labels: [] });
  // Left to right unless the program says "down", or the boxes do not fit across the message: then top to
  // bottom, whatever the program asked, so a diagram never scrolls sideways.
  const [narrow, setNarrow] = useState(false);
  const down = props.direction === 'down' || narrow;
  const key = JSON.stringify([nodes, edges, down]);
  useLayoutEffect(() => {
    const box = wrap.current; if (!box) return;
    const cols = box.firstElementChild;
    const draw = () => {
      if (!down) need.current = cols.scrollWidth;
      const tooWide = need.current > box.clientWidth + 2;
      if (tooWide !== narrow) { setNarrow(tooWide); return; }
      // Layout offsets (relative to the area, which positions the nodes), not screen rectangles: the page
      // shell is zoomed, and screen sizes would be zoomed twice when drawn.
      const at = id => { const n = box.querySelector(`[data-node="${CSS.escape(id)}"]`); return n && { left: n.offsetLeft, top: n.offsetTop, width: n.offsetWidth, height: n.offsetHeight }; };
      const drawn = edges.map((e, i) => {
        const a = at(e.from), b = at(e.to); if (!a || !b) return null;
        const x = r => r.left, y = r => r.top;
        const [x1, y1, x2, y2] = down
          ? [x(a) + a.width / 2, y(a) + a.height, x(b) + b.width / 2, y(b)]
          : [x(a) + a.width, y(a) + a.height / 2, x(b), y(b) + b.height / 2];
        const bend = down ? Math.max(24, (y2 - y1) / 2) : Math.max(24, (x2 - x1) / 2);
        const d = down ? `M${x1},${y1} C${x1},${y1 + bend} ${x2},${y2 - bend} ${x2},${y2 - 2}` : `M${x1},${y1} C${x1 + bend},${y1} ${x2 - bend},${y2} ${x2 - 2},${y2}`;
        return { d, from: e.from, to: e.to, label: labels[i], full: String(e.label || ''), x1, y1, x2, y2 };
      }).filter(Boolean);
      setLines({ paths: drawn, labels: placeLabels(drawn, down) });
    };
    draw();
    const watch = new ResizeObserver(() => requestAnimationFrame(draw));
    watch.observe(box); watch.observe(cols); for (const n of cols.querySelectorAll('[data-node]')) watch.observe(n);
    document.fonts?.ready.then(() => requestAnimationFrame(draw));
    return () => watch.disconnect();
  }, [key, narrow]);
  return h('figure', { className: 'zg-diagram' + (down ? ' down' : '') },
    props.title && h('figcaption', null, props.title),
    h('div', { className: 'zg-diagram-area', ref: wrap },
      h('div', { className: 'zg-diagram-cols', style: { gap: down ? (labels.some(Boolean) ? '56px' : undefined) : `${across}px` } }, ranks(nodes, edges).map((col, i) => h('div', { className: 'zg-diagram-col', key: i },
        col.map(n => h('div', { key: n.id, 'data-node': n.id, className: `zg-node zc-tone-${n.tone || 'neutral'}` },
          h('strong', null, n.label), n.detail && h('span', null, n.detail)))))),
      h('svg', { className: 'zg-diagram-lines', 'aria-hidden': true },
        h('defs', null, h('marker', { id: 'zg-arrow', viewBox: '0 0 10 10', refX: 9, refY: 5, markerWidth: 7, markerHeight: 7, orient: 'auto-start-reverse' }, h('path', { d: 'M0,0 L10,5 L0,10 z' }))),
        lines.paths.map((l, i) => h('path', { key: 'p' + i, d: l.d, markerEnd: 'url(#zg-arrow)' })),
        // Labels after every arrow, so no arrow is drawn over a label.
        lines.labels.map((l, i) => h('text', { key: 't' + i, x: l.x, y: l.y, textAnchor: l.anchor }, l.full !== l.label && h('title', null, l.full), l.label)))));
}
export const Diagram = defineComponent({
  name: 'Diagram',
  description: 'Boxes joined by arrows: an architecture, a data flow, a pipeline that branches, how services or tables connect. Columns are worked out from the arrows. direction "right" (default) or "down". Use StepFlow for a straight line of 2 to 6 stages.',
  props: z.object({ nodes: z.array(DiagramNode.ref), edges: z.array(DiagramEdge.ref).optional(), direction: z.enum(['right', 'down']).optional(), title: z.string().optional() }),
  component: DiagramView,
});

export const TreeItem = defineComponent({
  name: 'TreeItem',
  description: 'One line of a Tree: a label, its depth (0 for the top) and an optional short note.',
  props: z.object({ label: z.string(), depth: z.number(), note: z.string().optional() }),
  component: () => null,
});
// Branch glyphs for each line from the depths of the lines after it: ├─ when a sibling follows, └─ for the last.
function branches(items) {
  return items.map((item, i) => {
    const d = Math.max(0, Math.round(item.depth || 0));
    const later = items.slice(i + 1).map(x => Math.max(0, Math.round(x.depth || 0)));
    const continues = level => { for (const x of later) { if (x < level) return false; if (x === level) return true; } return false; };
    let prefix = '';
    for (let level = 1; level < d; level++) prefix += continues(level) ? '│  ' : '   ';
    if (d > 0) prefix += continues(d) ? '├─ ' : '└─ ';
    return { ...item, prefix, top: d === 0 };
  });
}
export const Tree = defineComponent({
  name: 'Tree',
  description: 'An indented hierarchy drawn with branch lines: entities and their children, a folder layout, a chain of records, an org chart. List items top to bottom; each item\'s depth sets its level.',
  props: z.object({ items: z.array(TreeItem.ref), title: z.string().optional() }),
  component: ({ props }) => h('figure', { className: 'zg-tree' }, props.title && h('figcaption', null, props.title),
    h('ul', null, branches(list(props.items)).map((item, i) => h('li', { key: i, className: item.top ? 'zg-top' : '' },
      h('span', { className: 'br' }, item.prefix), h('span', { className: 'lb' }, item.label), item.note && h('span', { className: 'nt' }, item.note))))),
});
