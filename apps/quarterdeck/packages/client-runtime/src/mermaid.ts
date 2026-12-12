export interface DiagramNode {
  readonly id: string;
  readonly label: string;
  readonly shape: "rect" | "round" | "diamond";
  readonly x: number;
  readonly y: number;
  readonly w: number;
  readonly h: number;
}

export interface DiagramEdge {
  readonly from: string;
  readonly to: string;
  readonly label: string;
  readonly arrow: boolean;
  readonly points: ReadonlyArray<readonly [number, number]>;
}

export interface Diagram {
  readonly width: number;
  readonly height: number;
  readonly nodes: ReadonlyArray<DiagramNode>;
  readonly edges: ReadonlyArray<DiagramEdge>;
}

type Shape = DiagramNode["shape"];
type Point = readonly [number, number];

interface Spec {
  readonly label: string;
  readonly shape: Shape;
}

interface Decl extends Spec {
  readonly id: string;
  readonly labelled: boolean;
  readonly end: number;
}

interface Link {
  readonly label: string;
  readonly arrow: boolean;
  readonly end: number;
}

interface Wire {
  readonly from: string;
  readonly to: string;
  readonly label: string;
  readonly arrow: boolean;
}

interface Graph {
  readonly nodes: Map<string, Spec>;
  readonly wires: Wire[];
}

interface Box extends Spec {
  readonly id: string;
  readonly w: number;
  readonly h: number;
}

const MAX_SOURCE = 8000;
const MAX_NODES = 40;
const MAX_EDGES = 80;
const MAX_LABEL = 80;
const PAD = 12;

const HEADER = /^(?:graph|flowchart)[ \t]+(TD|TB|LR)$/;
const ID = /[A-Za-z][A-Za-z0-9_]{0,31}(?![A-Za-z0-9_])/y;
const LINE_BREAK = /^br\s*\/?$/i;
const UNSUPPORTED_LABEL = /^[/\\]|[[\](){}"]/;

const RESERVED: ReadonlySet<string> = new Set([
  "subgraph",
  "end",
  "click",
  "style",
  "classDef",
  "class",
  "linkStyle",
  "direction",
  "graph",
  "flowchart",
  "href",
  "call",
  "default",
]);

const SHAPES: Readonly<Record<string, { readonly close: string; readonly shape: Shape }>> = {
  "[": { close: "]", shape: "rect" },
  "(": { close: ")", shape: "round" },
  "{": { close: "}", shape: "diamond" },
};

const skipSpace = (s: string, from: number): number => {
  let at = from;
  while (s.charAt(at) === " " || s.charAt(at) === "\t") at += 1;
  return at;
};

const stripTags = (raw: string): string => {
  let out = "";
  let at = 0;
  for (;;) {
    const open = raw.indexOf("<", at);
    const close = open < 0 ? -1 : raw.indexOf(">", open + 1);
    if (close < 0) return out + raw.slice(at);
    out += raw.slice(at, open);
    if (LINE_BREAK.test(raw.slice(open + 1, close))) out += " ";
    at = close + 1;
  }
};

const cleanLabel = (raw: string): string | null => {
  const text = raw.trim();
  const quoted = text.length > 1 && text.startsWith('"') && text.endsWith('"');
  const label = stripTags(quoted ? text.slice(1, -1) : text)
    .replace(/\s+/g, " ")
    .trim();
  return label.length > MAX_LABEL ? null : label;
};

const labelEnd = (s: string, start: number, close: string): number => {
  if (s.charAt(start) !== '"') {
    const stop = s.indexOf(close, start);
    return stop < 0 || UNSUPPORTED_LABEL.test(s.slice(start, stop)) ? -1 : stop;
  }
  const quote = s.indexOf('"', start + 1);
  const stop = quote < 0 ? -1 : skipSpace(s, quote + 1);
  return stop >= 0 && s.charAt(stop) === close ? stop : -1;
};

const readNode = (s: string, at: number): Decl | null => {
  ID.lastIndex = at;
  const id = ID.exec(s)?.[0];
  if (id === undefined || RESERVED.has(id)) return null;
  const open = at + id.length;
  const form = SHAPES[s.charAt(open)];
  if (form === undefined) return { id, label: id, shape: "rect", labelled: false, end: open };
  const start = skipSpace(s, open + 1);
  const stop = labelEnd(s, start, form.close);
  const label = stop < 0 ? null : cleanLabel(s.slice(start, stop));
  if (label === null) return null;
  return { id, label: label === "" ? id : label, shape: form.shape, labelled: true, end: stop + 1 };
};

const readLink = (s: string, at: number): Link | null => {
  if (!s.startsWith("--", at)) return null;
  const third = s.charAt(at + 2);
  if (third === ">" || third === "-") {
    const after = s.charAt(at + 3);
    if (after === "-" || after === ">") return null;
    if (after !== "|") return { label: "", arrow: third === ">", end: at + 3 };
    const bar = s.indexOf("|", at + 4);
    const label = bar < 0 ? null : cleanLabel(s.slice(at + 4, bar));
    return label === null ? null : { label, arrow: third === ">", end: bar + 1 };
  }
  if (third !== " " && third !== "\t") return null;
  const tail = s.indexOf("--", at + 3);
  const kind = tail < 0 ? "" : s.charAt(tail + 2);
  const after = s.charAt(tail + 3);
  if ((kind !== ">" && kind !== "-") || after === "-" || after === ">" || after === "|") return null;
  const label = cleanLabel(s.slice(at + 3, tail));
  return label === null || label === "" ? null : { label, arrow: kind === ">", end: tail + 3 };
};

const declare = (graph: Graph, decl: Decl): boolean => {
  const known = graph.nodes.has(decl.id);
  if (!known && graph.nodes.size >= MAX_NODES) return false;
  if (!known || decl.labelled) graph.nodes.set(decl.id, { label: decl.label, shape: decl.shape });
  return true;
};

const readStatement = (s: string, graph: Graph): boolean => {
  let node = readNode(s, 0);
  if (node === null || !declare(graph, node)) return false;
  let at = skipSpace(s, node.end);
  while (at < s.length) {
    const link = readLink(s, at);
    const next = link === null ? null : readNode(s, skipSpace(s, link.end));
    if (link === null || next === null || next.id === node.id) return false;
    if (!declare(graph, next) || graph.wires.length >= MAX_EDGES) return false;
    graph.wires.push({ from: node.id, to: next.id, label: link.label, arrow: link.arrow });
    node = next;
    at = skipSpace(s, next.end);
  }
  return true;
};

const layering = (ids: ReadonlyArray<string>, wires: ReadonlyArray<Wire>): Map<string, number> => {
  const targets = new Map<string, string[]>();
  for (const wire of wires) {
    const known = targets.get(wire.from);
    if (known === undefined) targets.set(wire.from, [wire.to]);
    else known.push(wire.to);
  }
  const state = new Map<string, "open" | "done">();
  const forward = new Map<string, ReadonlyArray<string>>();
  const order: string[] = [];
  const visit = (id: string): void => {
    state.set(id, "open");
    const kept: string[] = [];
    for (const next of targets.get(id) ?? []) {
      const seen = state.get(next);
      if (seen === "open") continue;
      kept.push(next);
      if (seen === undefined) visit(next);
    }
    forward.set(id, kept);
    state.set(id, "done");
    order.push(id);
  };
  for (const id of ids) if (!state.has(id)) visit(id);
  const layer = new Map<string, number>();
  for (let k = order.length - 1; k >= 0; k -= 1) {
    const id = order[k] ?? "";
    const base = layer.get(id) ?? 0;
    layer.set(id, base);
    for (const next of forward.get(id) ?? []) layer.set(next, Math.max(layer.get(next) ?? 0, base + 1));
  }
  return layer;
};

const boxOf = (id: string, spec: Spec): Box => {
  const w = Math.min(260, Math.max(72, spec.label.length * 8 + 28));
  return spec.shape === "diamond" ? { ...spec, id, w: w + 24, h: 56 } : { ...spec, id, w, h: 40 };
};

const arrange = (graph: Graph, horizontal: boolean): Diagram => {
  const layerOf = layering([...graph.nodes.keys()], graph.wires);
  const layers: Box[][] = [];
  for (const [id, spec] of graph.nodes) {
    const k = layerOf.get(id) ?? 0;
    while (layers.length <= k) layers.push([]);
    layers[k]?.push(boxOf(id, spec));
  }
  const layerGap = horizontal ? 56 : 44;
  const nodeGap = horizontal ? 20 : 28;
  const spans = layers.map(
    (layer) => layer.reduce((sum, box) => sum + (horizontal ? box.h : box.w), 0) + nodeGap * (layer.length - 1),
  );
  const widest = Math.max(...spans);
  const placed = new Map<string, DiagramNode>();
  let main = PAD - layerGap;
  layers.forEach((layer, k) => {
    main += layerGap;
    const thick = Math.max(...layer.map((box) => (horizontal ? box.w : box.h)));
    let cross = PAD + Math.floor((widest - (spans[k] ?? 0)) / 2);
    for (const box of layer) {
      const inset = main + Math.floor((thick - (horizontal ? box.w : box.h)) / 2);
      placed.set(box.id, { ...box, x: horizontal ? inset : cross, y: horizontal ? cross : inset });
      cross += (horizontal ? box.h : box.w) + nodeGap;
    }
    main += thick;
  });
  const edges = graph.wires.flatMap((wire): DiagramEdge[] => {
    const a = placed.get(wire.from);
    const b = placed.get(wire.to);
    if (a === undefined || b === undefined) return [];
    const forward = (layerOf.get(wire.to) ?? 0) > (layerOf.get(wire.from) ?? 0);
    const below = (n: DiagramNode): Point => [n.x + n.w / 2, n.y + n.h];
    const beside = (n: DiagramNode): Point => [n.x + n.w, n.y + n.h / 2];
    const entry: Point = horizontal ? [b.x, b.y + b.h / 2] : [b.x + b.w / 2, b.y];
    const exit = horizontal === forward ? beside : below;
    return [{ ...wire, points: [exit(a), forward ? entry : exit(b)] }];
  });
  return {
    width: (horizontal ? main : widest + PAD) + PAD,
    height: (horizontal ? widest + PAD : main) + PAD,
    nodes: [...graph.nodes.keys()].flatMap((id) => placed.get(id) ?? []),
    edges,
  };
};

export const layoutMermaid = (source: string): Diagram | null => {
  if (source.length > MAX_SOURCE || /javascript:/i.test(source)) return null;
  const graph: Graph = { nodes: new Map(), wires: [] };
  let direction: string | null = null;
  for (const raw of source.split(/\r\n?|\n/)) {
    const line = raw.trim();
    if (line === "") continue;
    if (direction !== null && line.startsWith("%%")) {
      if (line.startsWith("%%{")) return null;
      continue;
    }
    for (const part of line.split(";")) {
      const statement = part.trim();
      if (direction === null) {
        direction = HEADER.exec(statement)?.[1] ?? null;
        if (direction === null) return null;
      } else if (statement !== "" && !readStatement(statement, graph)) {
        return null;
      }
    }
  }
  if (direction === null || graph.nodes.size === 0) return null;
  return arrange(graph, direction === "LR");
};
