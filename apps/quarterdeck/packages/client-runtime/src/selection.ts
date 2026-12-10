export interface Selection {
  readonly keys: ReadonlySet<string>;
  readonly anchor: string | null;
  readonly cursor: string | null;
}

export const EMPTY_SELECTION: Selection = { keys: new Set(), anchor: null, cursor: null };

export const toggleKey = (held: Selection, key: string): Selection => {
  const keys = new Set(held.keys);
  if (keys.has(key)) {
    keys.delete(key);
  } else {
    keys.add(key);
  }
  if (keys.size === 0) return EMPTY_SELECTION;
  return { keys, anchor: key, cursor: key };
};

const span = (order: ReadonlyArray<string>, from: string, to: string): ReadonlyArray<string> => {
  const first = order.indexOf(from);
  const last = order.indexOf(to);
  if (first === -1 || last === -1) return last === -1 ? [] : [to];
  return order.slice(Math.min(first, last), Math.max(first, last) + 1);
};

export const rangeTo = (held: Selection, key: string, order: ReadonlyArray<string>): Selection => {
  const anchor = held.anchor !== null && order.includes(held.anchor) ? held.anchor : key;
  const keys = span(order, anchor, key);
  if (keys.length === 0) return held;
  return { keys: new Set(keys), anchor, cursor: key };
};

export const extendBy = (
  held: Selection,
  order: ReadonlyArray<string>,
  step: 1 | -1,
  from: string | null,
): Selection => {
  const start = held.cursor ?? from;
  if (start === null) return held;
  const at = order.indexOf(start);
  if (at === -1) return held;
  const seeded = held.anchor === null ? { keys: new Set([start]), anchor: start, cursor: start } : held;
  const next = order[Math.min(order.length - 1, Math.max(0, at + step))];
  if (next === undefined) return seeded;
  return rangeTo(seeded, next, order);
};

export const selectAll = (order: ReadonlyArray<string>): Selection => {
  const last = order.at(-1);
  if (last === undefined) return EMPTY_SELECTION;
  return { keys: new Set(order), anchor: order[0] ?? last, cursor: last };
};

export const pruneSelection = (held: Selection, order: ReadonlyArray<string>): Selection => {
  if (held.keys.size === 0) return held;
  const present = new Set(order);
  const keys = new Set([...held.keys].filter((key) => present.has(key)));
  if (keys.size === held.keys.size) return held;
  if (keys.size === 0) return EMPTY_SELECTION;
  return {
    keys,
    anchor: held.anchor !== null && keys.has(held.anchor) ? held.anchor : null,
    cursor: held.cursor !== null && keys.has(held.cursor) ? held.cursor : null,
  };
};

export const inOrder = (held: Selection, order: ReadonlyArray<string>): ReadonlyArray<string> =>
  order.filter((key) => held.keys.has(key));
