export const ROW = '[data-testid="msg-row"]';
const BODY = "[data-msg-body]";
const BLOCKS = "p, li, pre, h3, blockquote, [data-block]";

interface Segment {
  readonly node: Text;
  readonly start: number;
}

interface TextModel {
  readonly text: string;
  readonly segments: ReadonlyArray<Segment>;
}

export const rowOf = (node: Node | null): HTMLElement | null => {
  const element = node instanceof Element ? node : (node?.parentElement ?? null);
  return element?.closest<HTMLElement>(ROW) ?? null;
};

export const rowByKey = (scroller: HTMLElement, key: string): HTMLElement | null =>
  scroller.querySelector<HTMLElement>(`${ROW}[data-key="${CSS.escape(key)}"]`);

export const bodyOf = (row: HTMLElement): HTMLElement | null => row.querySelector<HTMLElement>(BODY);

export const modelOf = (body: HTMLElement): TextModel => {
  const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT, {
    acceptNode: (node) =>
      node.parentElement?.closest("[data-chrome]") === null ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_REJECT,
  });
  const segments: Array<Segment> = [];
  let text = "";
  let block: Element | null = null;
  for (let node = walker.nextNode(); node !== null; node = walker.nextNode()) {
    const here = node.parentElement?.closest(BLOCKS) ?? null;
    if (text !== "" && here !== block) text += "\n";
    block = here;
    segments.push({ node: node as Text, start: text.length });
    text += node.nodeValue ?? "";
  }
  return { text, segments };
};

export const rangeIn = (model: TextModel, start: number, end: number): Range | null => {
  let first: Segment | undefined;
  let last: Segment | undefined;
  for (const segment of model.segments) {
    const stop = segment.start + segment.node.length;
    if (first === undefined && start < stop) first = segment;
    if (end > segment.start) last = segment;
  }
  if (first === undefined || last === undefined) return null;
  const range = document.createRange();
  range.setStart(first.node, Math.max(0, start - first.start));
  range.setEnd(last.node, Math.min(last.node.length, end - last.start));
  return range;
};

export const offsetsIn = (
  model: TextModel,
  range: Range,
): { readonly start: number; readonly end: number } | null => {
  let start = -1;
  let end = -1;
  for (const segment of model.segments) {
    if (!range.intersectsNode(segment.node)) continue;
    const from = segment.node === range.startContainer ? range.startOffset : 0;
    const to = segment.node === range.endContainer ? range.endOffset : segment.node.length;
    if (to <= from) continue;
    if (start === -1) start = segment.start + from;
    end = segment.start + to;
  }
  return start === -1 ? null : { start, end };
};

export const paint = (name: string, ranges: ReadonlyArray<Range>): boolean => {
  if (typeof CSS === "undefined" || !("highlights" in CSS) || typeof Highlight === "undefined") return false;
  if (ranges.length === 0) {
    CSS.highlights.delete(name);
    return true;
  }
  CSS.highlights.set(name, new Highlight(...ranges));
  return true;
};
