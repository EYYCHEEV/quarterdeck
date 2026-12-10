export type Inline =
  | { readonly t: "text"; readonly text: string }
  | { readonly t: "code"; readonly text: string }
  | { readonly t: "strong"; readonly kids: ReadonlyArray<Inline> }
  | { readonly t: "em"; readonly kids: ReadonlyArray<Inline> }
  | { readonly t: "link"; readonly href: string; readonly kids: ReadonlyArray<Inline> }
  | { readonly t: "mention"; readonly name: string }
  | { readonly t: "br" };

export type Block =
  | { readonly t: "p"; readonly kids: ReadonlyArray<Inline> }
  | { readonly t: "h"; readonly level: 1 | 2 | 3; readonly kids: ReadonlyArray<Inline> }
  | { readonly t: "code"; readonly lang: string; readonly text: string }
  | { readonly t: "mermaid"; readonly text: string }
  | { readonly t: "quote"; readonly kids: ReadonlyArray<Block> }
  | {
      readonly t: "list";
      readonly ordered: boolean;
      readonly items: ReadonlyArray<ReadonlyArray<Inline>>;
    }
  | { readonly t: "rule" };

type Mark = "*" | "_";

interface Delim {
  readonly t: "delim";
  readonly mark: Mark;
  readonly count: number;
  readonly opens: boolean;
  readonly closes: boolean;
}

type Token = Inline | Delim;

interface Frame {
  readonly mark: Mark | null;
  readonly count: number;
  readonly closes: boolean;
  left: number;
  kids: Inline[];
  depth: number;
}

interface Ticks {
  readonly starts: number[];
  next: number;
}

interface Fence {
  readonly mark: string;
  readonly size: number;
  readonly lang: string;
}

interface Item {
  readonly indent: number;
  readonly ordered: boolean;
  readonly text: string;
}

interface Tail {
  readonly end: number;
  readonly dest: string;
}

const MAX_SOURCE = 200000;
const MAX_QUOTE_DEPTH = 4;
const MAX_EMPHASIS_DEPTH = 6;
const MAX_PAREN_DEPTH = 32;
const TRAILING = ".,;:!?)";
const DROPPED = ["script", "style", "iframe", "object", "embed", "template", "noscript", "svg", "math"];

const SPACE = /\s/;
const NON_SPACE = /\S/;
const PUNCT = /[\p{P}\p{S}]/u;
const WORD = /[A-Za-z0-9]/;
const CONTROL = /\p{Cc}/gu;
const SCHEME = /^(?:https?:\/\/|mailto:)/i;
const LOCAL_PATH = /^\/[^/\\]/;
const ESCAPED = /\\([\p{P}\p{S}])/gu;
const LINK_RUN = /(https?:\/\/)[^\s<>"`*[\]\\]+/iy;
const MENTION = /[A-Za-z][A-Za-z0-9_-]{0,31}(?![A-Za-z0-9_-])/y;
const TAG = /[A-Za-z][A-Za-z0-9-]*/y;
const FENCE_OPEN = /^ {0,3}(`{3,}|~{3,})(.*)$/;
const FENCE_CLOSE = /^ {0,3}(`{3,}|~{3,})[ \t]*$/;
const LANG = /^[A-Za-z0-9_+#.-]+/;
const HEADING = /^ {0,3}(#+)(?:[ \t]+(.*))?$/;
const RULE = /^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$/;
const QUOTE = /^ {0,3}>[ \t]?(.*)$/;
const QUOTE_MARKS = /^(?:[ \t]*>)+/;
const BULLET = /^([ \t]*)(?:[-*+]|(\d{1,9})[.)])[ \t]+(\S.*)$/;

const ELEMENT_END: ReadonlyMap<string, RegExp> = new Map(
  DROPPED.map((name) => [name, new RegExp(`</${name}(?![A-Za-z0-9-])`, "gi")]),
);

const normalize = (source: string): string =>
  source
    .slice(0, MAX_SOURCE * 2)
    .replace(/\r\n?/g, "\n")
    .slice(0, MAX_SOURCE);

const isSpace = (ch: string): boolean => ch === "" || SPACE.test(ch);

const isAsciiPunct = (code: number): boolean =>
  (code > 32 && code < 48) ||
  (code > 57 && code < 65) ||
  (code > 90 && code < 97) ||
  (code > 122 && code < 127);

const pushInline = (out: Inline[], node: Inline): void => {
  if (node.t !== "text") {
    out.push(node);
    return;
  }
  if (node.text === "") return;
  const last = out[out.length - 1];
  if (last !== undefined && last.t === "text") {
    out[out.length - 1] = { t: "text", text: last.text + node.text };
    return;
  }
  out.push(node);
};

const inlineText = (kids: ReadonlyArray<Inline>): string => {
  let out = "";
  for (const kid of kids) {
    if (kid.t === "text" || kid.t === "code") out += kid.text;
    else if (kid.t === "mention") out += `@${kid.name}`;
    else if (kid.t === "br") out += "\n";
    else out += inlineText(kid.kids);
  }
  return out;
};

const safeHref = (raw: string): string | null => {
  const href = raw.replace(CONTROL, "").trim();
  const scheme = SCHEME.exec(href)?.[0];
  if (scheme === undefined) return LOCAL_PATH.test(href) ? href : null;
  return href.length > scheme.length ? scheme.toLowerCase() + href.slice(scheme.length) : null;
};

const foldAbove = (stack: Frame[], base: number): void => {
  const target = stack[base];
  if (target === undefined) return;
  for (let k = base + 1; k < stack.length; k += 1) {
    const frame = stack[k];
    if (frame === undefined || frame.mark === null) continue;
    pushInline(target.kids, { t: "text", text: frame.mark.repeat(frame.left) });
    for (const kid of frame.kids) pushInline(target.kids, kid);
    target.depth = Math.max(target.depth, frame.depth);
  }
  stack.length = base + 1;
};

const openerFor = (stack: ReadonlyArray<Frame>, token: Delim, floor: number): number => {
  for (let at = stack.length - 1; at > floor; at -= 1) {
    const frame = stack[at];
    if (frame === undefined || frame.mark !== token.mark) continue;
    const mixed = frame.closes || token.opens;
    if (!mixed || token.count % 3 === 0 || (frame.count + token.count) % 3 !== 0) return at;
  }
  return 0;
};

const resolveEmphasis = (tokens: ReadonlyArray<Token>): Inline[] => {
  const root: Frame = { mark: null, count: 0, closes: false, left: 0, kids: [], depth: 0 };
  const stack: Frame[] = [root];
  const floors: number[] = Array.from({ length: 12 }, () => 0);
  let top = root;
  for (const token of tokens) {
    if (token.t !== "delim") {
      pushInline(top.kids, token);
      continue;
    }
    const key = (token.mark === "*" ? 0 : 6) + (token.opens ? 3 : 0) + (token.count % 3);
    let left = token.count;
    while (token.closes && left > 0) {
      const at = openerFor(stack, token, floors[key] ?? 0);
      const frame = stack[at];
      const below = stack[at - 1];
      if (frame === undefined || below === undefined) {
        floors[key] = stack.length - 1;
        break;
      }
      foldAbove(stack, at);
      const used = left >= 2 && frame.left >= 2 ? 2 : 1;
      left -= used;
      frame.left -= used;
      if (frame.kids.length > 0 && frame.depth < MAX_EMPHASIS_DEPTH) {
        frame.kids = [used === 2 ? { t: "strong", kids: frame.kids } : { t: "em", kids: frame.kids }];
        frame.depth += 1;
      }
      top = frame;
      if (frame.left === 0) {
        stack.pop();
        for (const kid of frame.kids) pushInline(below.kids, kid);
        below.depth = Math.max(below.depth, frame.depth);
        top = below;
      }
      for (let k = 0; k < floors.length; k += 1) floors[k] = Math.min(floors[k] ?? 0, stack.length - 1);
    }
    if (left === 0) continue;
    if (token.opens) {
      top = { mark: token.mark, count: token.count, closes: token.closes, left, kids: [], depth: 0 };
      stack.push(top);
    } else {
      pushInline(top.kids, { t: "text", text: token.mark.repeat(left) });
    }
  }
  foldAbove(stack, 0);
  return root.kids;
};

const delimAt = (s: string, at: number, end: number, mark: Mark): Delim | null => {
  const before = s.charAt(at - 1);
  const after = s.charAt(end);
  const spaceBefore = isSpace(before);
  const spaceAfter = isSpace(after);
  const punctBefore = PUNCT.test(before);
  const punctAfter = PUNCT.test(after);
  const left = !spaceAfter && (!punctAfter || spaceBefore || punctBefore);
  const right = !spaceBefore && (!punctBefore || spaceAfter || punctAfter);
  const opens = mark === "*" ? left : left && (!right || punctBefore);
  const closes = mark === "*" ? right : right && (!left || punctAfter);
  return opens || closes ? { t: "delim", mark, count: end - at, opens, closes } : null;
};

const indexTicks = (s: string): Map<number, Ticks> => {
  const runs = new Map<number, Ticks>();
  let at = s.indexOf("`");
  while (at >= 0) {
    let end = at + 1;
    while (s.charAt(end) === "`") end += 1;
    const known = runs.get(end - at);
    if (known === undefined) runs.set(end - at, { starts: [at], next: 0 });
    else known.starts.push(at);
    at = s.indexOf("`", end);
  }
  return runs;
};

const closingTick = (ticks: Map<number, Ticks>, size: number, from: number): number => {
  const runs = ticks.get(size);
  if (runs === undefined) return -1;
  while ((runs.starts[runs.next] ?? from) < from) runs.next += 1;
  return runs.starts[runs.next] ?? -1;
};

const codeText = (raw: string): string => {
  const text = raw.replace(/\n/g, " ");
  const padded = text.length > 2 && text.startsWith(" ") && text.endsWith(" ");
  return padded && NON_SPACE.test(text) ? text.slice(1, -1) : text;
};

const htmlEnd = (s: string, at: number, lastClose: number): number => {
  if (s.startsWith("!--", at + 1)) {
    const end = s.indexOf("-->", at + 2);
    return end < 0 ? s.length : end + 3;
  }
  const lead = s.charAt(at + 1);
  const start = lead === "/" || lead === "!" ? at + 2 : at + 1;
  TAG.lastIndex = start;
  const name = TAG.exec(s)?.[0];
  if (name === undefined) return -1;
  const stop = start + name.length;
  const edge = s.charAt(stop);
  if (lead !== "!" && edge !== "" && edge !== ">" && edge !== "/" && !SPACE.test(edge)) return -1;
  const closer = lead === "/" || lead === "!" ? undefined : ELEMENT_END.get(name.toLowerCase());
  if (closer === undefined) return stop > lastClose ? -1 : s.indexOf(">", stop) + 1;
  closer.lastIndex = stop;
  if (closer.exec(s) === null) return s.length;
  const end = s.indexOf(">", closer.lastIndex);
  return end < 0 ? s.length : end + 1;
};

const urlEnd = (s: string, at: number): number => {
  LINK_RUN.lastIndex = at;
  const match = LINK_RUN.exec(s);
  if (match === null) return -1;
  let end = at + match[0].length;
  while (TRAILING.includes(s.charAt(end - 1))) end -= 1;
  return end > at + (match[1] ?? "").length ? end : -1;
};

const skipSpace = (s: string, from: number): number => {
  let at = from;
  while (at < s.length && SPACE.test(s.charAt(at))) at += 1;
  return at;
};

const linkTail = (s: string, open: number): Tail | null => {
  const start = skipSpace(s, open + 1);
  let at = start;
  let depth = 0;
  while (at < s.length) {
    const ch = s.charAt(at);
    if (ch === "\\") {
      at += 2;
      continue;
    }
    if (SPACE.test(ch)) break;
    if (ch === "(") {
      depth += 1;
      if (depth > MAX_PAREN_DEPTH) return null;
    }
    if (ch === ")") {
      if (depth === 0) break;
      depth -= 1;
    }
    at += 1;
  }
  if (depth !== 0 || at >= s.length) return null;
  const raw = s.slice(start, at);
  let end = skipSpace(s, at);
  const quote = s.charAt(end);
  if (quote === '"' || quote === "'") {
    const close = s.indexOf(quote, end + 1);
    if (close < 0) return null;
    end = skipSpace(s, close + 1);
  }
  if (s.charAt(end) !== ")") return null;
  const inner = raw.startsWith("<") && raw.endsWith(">") ? raw.slice(1, -1) : raw;
  return { end: end + 1, dest: inner.replace(ESCAPED, "$1") };
};

const linkKids = (tokens: ReadonlyArray<Token>, start: number): Inline[] => {
  const flat: Token[] = [];
  for (let k = start; k < tokens.length; k += 1) {
    const token = tokens[k];
    if (token === undefined) continue;
    if (token.t === "link") for (const kid of token.kids) flat.push(kid);
    else if (token.t === "mention") flat.push({ t: "text", text: `@${token.name}` });
    else flat.push(token);
  }
  return resolveEmphasis(flat);
};

const isBlankInline = (kid: Inline | undefined): boolean =>
  kid === undefined || kid.t === "br" || (kid.t === "text" && !NON_SPACE.test(kid.text));

const tidy = (kids: ReadonlyArray<Inline>): ReadonlyArray<Inline> => {
  let start = 0;
  let end = kids.length;
  while (start < end && isBlankInline(kids[start])) start += 1;
  while (end > start && isBlankInline(kids[end - 1])) end -= 1;
  const out = kids.slice(start, end);
  const first = out[0];
  if (first?.t === "text") out[0] = { t: "text", text: first.text.trimStart() };
  const last = out[out.length - 1];
  if (last?.t === "text") out[out.length - 1] = { t: "text", text: last.text.trimEnd() };
  return out;
};

const parseInlines = (s: string): ReadonlyArray<Inline> => {
  const tokens: Token[] = [];
  const brackets: number[] = [];
  const lastClose = s.lastIndexOf(">");
  let ticks: Map<number, Ticks> | null = null;
  let frozen = 0;
  let from = 0;
  let at = 0;
  const cut = (start: number, end: number, token: Token | null): void => {
    if (start > from) tokens.push({ t: "text", text: s.slice(from, start) });
    if (token !== null) tokens.push(token);
    from = end;
    at = end;
  };
  while (at < s.length) {
    const ch = s.charAt(at);
    switch (ch) {
      case "\n": {
        cut(at, at + 1, { t: "br" });
        break;
      }
      case "\\": {
        const next = s.charCodeAt(at + 1);
        if (next === 10) {
          cut(at, at + 1, null);
        } else if (isAsciiPunct(next)) {
          cut(at, at + 1, null);
          at += 1;
        } else {
          at += 1;
        }
        break;
      }
      case "`": {
        let end = at + 1;
        while (s.charAt(end) === "`") end += 1;
        ticks ??= indexTicks(s);
        const close = closingTick(ticks, end - at, end);
        if (close < 0) at = end;
        else cut(at, close + end - at, { t: "code", text: codeText(s.slice(end, close)) });
        break;
      }
      case "<": {
        const end = htmlEnd(s, at, lastClose);
        if (end >= 0) {
          cut(at, end, null);
          break;
        }
        const stop = urlEnd(s, at + 1);
        const text = stop >= 0 && s.charAt(stop) === ">" ? s.slice(at + 1, stop) : "";
        const href = text === "" ? null : safeHref(text);
        if (href === null) at += 1;
        else cut(at, stop + 1, { t: "link", href, kids: [{ t: "text", text }] });
        break;
      }
      case "!": {
        if (s.charAt(at + 1) === "[") {
          cut(at, at + 2, { t: "text", text: "![" });
          brackets.push(tokens.length - 1);
        } else {
          at += 1;
        }
        break;
      }
      case "[": {
        cut(at, at + 1, { t: "text", text: "[" });
        brackets.push(tokens.length - 1);
        break;
      }
      case "]": {
        const opener = brackets.pop();
        const active = brackets.length >= frozen;
        frozen = Math.min(frozen, brackets.length);
        const tail = active && s.charAt(at + 1) === "(" ? linkTail(s, at + 1) : null;
        if (opener === undefined || tail === null) {
          at += 1;
          break;
        }
        cut(at, tail.end, null);
        const kids = linkKids(tokens, opener + 1);
        tokens.length = opener;
        const href = safeHref(tail.dest);
        if (href === null) {
          for (const kid of kids) tokens.push(kid);
          break;
        }
        const visible = NON_SPACE.test(inlineText(kids));
        tokens.push({ t: "link", href, kids: visible ? kids : [{ t: "text", text: href }] });
        frozen = brackets.length;
        break;
      }
      case "*":
      case "_": {
        let end = at + 1;
        while (s.charAt(end) === ch) end += 1;
        const delim = delimAt(s, at, end, ch);
        if (delim === null) at = end;
        else cut(at, end, delim);
        break;
      }
      case "@": {
        const before = s.charAt(at - 1);
        MENTION.lastIndex = at + 1;
        const name = before === "(" || isSpace(before) ? MENTION.exec(s)?.[0] : undefined;
        if (name === undefined) at += 1;
        else cut(at, at + 1 + name.length, { t: "mention", name });
        break;
      }
      case "h":
      case "H": {
        const end = WORD.test(s.charAt(at - 1)) ? -1 : urlEnd(s, at);
        const text = end < 0 ? "" : s.slice(at, end);
        const href = text === "" ? null : safeHref(text);
        if (href === null) at += 1;
        else cut(at, end, { t: "link", href, kids: [{ t: "text", text }] });
        break;
      }
      default: {
        at += 1;
      }
    }
  }
  cut(s.length, s.length, null);
  return tidy(resolveEmphasis(tokens));
};

const openFence = (line: string): Fence | null => {
  const match = FENCE_OPEN.exec(line);
  const run = match?.[1];
  if (run === undefined) return null;
  const info = (match?.[2] ?? "").trim();
  const mark = run.charAt(0);
  if (mark === "`" && info.includes("`")) return null;
  return { mark, size: run.length, lang: (LANG.exec(info)?.[0] ?? "").toLowerCase() };
};

const closesFence = (line: string, fence: Fence): boolean => {
  const run = FENCE_CLOSE.exec(line)?.[1];
  return run !== undefined && run.startsWith(fence.mark) && run.length >= fence.size;
};

const headingText = (raw: string): string => {
  const text = raw.trim();
  let end = text.length;
  while (end > 0 && text.charAt(end - 1) === "#") end -= 1;
  if (end === text.length) return text;
  if (end === 0) return "";
  return isSpace(text.charAt(end - 1)) ? text.slice(0, end).trimEnd() : text;
};

const listItem = (line: string): Item | null => {
  if (RULE.test(line)) return null;
  const match = BULLET.exec(line);
  if (match === null) return null;
  return {
    indent: (match[1] ?? "").replace(/\t/g, "    ").length,
    ordered: match[2] !== undefined,
    text: (match[3] ?? "").trimEnd(),
  };
};

const startsBlock = (line: string, depth: number): boolean =>
  openFence(line) !== null ||
  HEADING.test(line) ||
  RULE.test(line) ||
  (depth < MAX_QUOTE_DEPTH && QUOTE.test(line));

const parseBlocks = (lines: ReadonlyArray<string>, depth: number): ReadonlyArray<Block> => {
  const out: Block[] = [];
  let para: string[] = [];
  let at = 0;
  const flush = (): void => {
    if (para.length === 0) return;
    const kids = parseInlines(para.join("\n"));
    para = [];
    if (kids.length > 0) out.push({ t: "p", kids });
  };
  while (at < lines.length) {
    const line = lines[at] ?? "";
    at += 1;
    if (!NON_SPACE.test(line)) {
      flush();
      continue;
    }
    const fence = openFence(line);
    if (fence !== null) {
      flush();
      const start = at;
      while (at < lines.length && !closesFence(lines[at] ?? "", fence)) at += 1;
      const text = lines.slice(start, at).join("\n");
      at += 1;
      if (text === "") continue;
      out.push(fence.lang === "mermaid" ? { t: "mermaid", text } : { t: "code", lang: fence.lang, text });
      continue;
    }
    const heading = HEADING.exec(line);
    if (heading !== null) {
      flush();
      const hashes = (heading[1] ?? "").length;
      const level = hashes >= 3 ? 3 : hashes === 2 ? 2 : 1;
      const kids = parseInlines(headingText(heading[2] ?? ""));
      if (kids.length > 0) out.push({ t: "h", level, kids });
      continue;
    }
    if (RULE.test(line)) {
      flush();
      out.push({ t: "rule" });
      continue;
    }
    const quoted = QUOTE.exec(line);
    if (quoted !== null && depth >= MAX_QUOTE_DEPTH) {
      const rest = line.replace(QUOTE_MARKS, "").trim();
      if (rest !== "") para.push(rest);
      continue;
    }
    if (quoted !== null) {
      flush();
      const inner = [quoted[1] ?? ""];
      for (let next = QUOTE.exec(lines[at] ?? ""); at < lines.length && next !== null; ) {
        inner.push(next[1] ?? "");
        at += 1;
        next = QUOTE.exec(lines[at] ?? "");
      }
      const kids = parseBlocks(inner, depth + 1);
      if (kids.length > 0) out.push({ t: "quote", kids });
      continue;
    }
    const item = listItem(line);
    if (item === null) {
      para.push(line.trim());
      continue;
    }
    flush();
    const joins = (other: Item | null): other is Item =>
      other !== null && (other.indent > item.indent || other.ordered === item.ordered);
    const texts: string[] = [];
    let current = item.text;
    while (at < lines.length) {
      const next = lines[at] ?? "";
      if (!NON_SPACE.test(next)) {
        let ahead = at + 1;
        while (ahead < lines.length && !NON_SPACE.test(lines[ahead] ?? "")) ahead += 1;
        if (ahead >= lines.length || !joins(listItem(lines[ahead] ?? ""))) break;
        at = ahead;
        continue;
      }
      if (startsBlock(next, depth)) break;
      const more = listItem(next);
      if (more === null) {
        current += `\n${next.trim()}`;
        at += 1;
        continue;
      }
      if (!joins(more)) break;
      texts.push(current);
      current = more.text;
      at += 1;
    }
    texts.push(current);
    const items = texts.map(parseInlines).filter((kids) => kids.length > 0);
    if (items.length > 0) out.push({ t: "list", ordered: item.ordered, items });
  }
  flush();
  return out;
};

const blockText = (block: Block): string | null => {
  switch (block.t) {
    case "p":
    case "h":
      return inlineText(block.kids);
    case "code":
    case "mermaid":
      return block.text;
    case "quote":
      return plainText(block.kids);
    case "list":
      return block.items.map(inlineText).join("\n");
    case "rule":
      return null;
  }
};

export const parseMarkdown = (source: string): ReadonlyArray<Block> =>
  parseBlocks(normalize(source).split("\n"), 0);

export const hasOpenFence = (source: string): boolean => {
  let open: Fence | null = null;
  for (const line of normalize(source).split("\n")) {
    if (open === null) open = openFence(line);
    else if (closesFence(line, open)) open = null;
  }
  return open !== null;
};

export const plainText = (blocks: ReadonlyArray<Block>): string => {
  const parts: string[] = [];
  for (const block of blocks) {
    const text = blockText(block);
    if (text !== null) parts.push(text);
  }
  return parts.join("\n");
};
