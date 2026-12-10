import type { Ask, Card } from "@quarterdeck/contracts";

export interface Sortable {
  readonly sort: readonly [number, number, number, number];
  readonly askId: string;
  readonly ledgerId: string;
}

export const compareQueue = (left: Sortable, right: Sortable): number => {
  for (let index = 0; index < 4; index += 1) {
    const gap = (left.sort[index] ?? 0) - (right.sort[index] ?? 0);
    if (gap !== 0) return gap;
  }
  if (left.askId !== right.askId) return left.askId < right.askId ? -1 : 1;
  if (left.ledgerId !== right.ledgerId) return left.ledgerId < right.ledgerId ? -1 : 1;
  return 0;
};

export const sortCards = (cards: ReadonlyArray<Card>): ReadonlyArray<Card> =>
  cards.toSorted((left, right) =>
    compareQueue(
      { sort: left.sort, askId: left.origin.askId, ledgerId: left.origin.ledgerId },
      { sort: right.sort, askId: right.origin.askId, ledgerId: right.origin.ledgerId },
    ),
  );

export const sortAsks = (asks: ReadonlyArray<Ask>): ReadonlyArray<Ask> =>
  asks.toSorted((left, right) =>
    compareQueue(
      { sort: left.sort, askId: left.id, ledgerId: left.ledgerId },
      { sort: right.sort, askId: right.id, ledgerId: right.ledgerId },
    ),
  );
