import type { Ask, Card, Lifecycle, ProjectSummary, QueueEntry } from "@quarterdeck/contracts";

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

export const projectsOf = (asks: ReadonlyArray<Ask>): ReadonlyArray<ProjectSummary> =>
  [...new Set(asks.map((ask) => ask.project))].toSorted().map((project) => {
    const lanes = asks.filter((ask) => ask.project === project);
    const tally = (life: Lifecycle): number => lanes.filter((ask) => ask.lifecycle === life).length;
    return {
      project,
      counts: { waiting: tally("waiting"), active: tally("active"), stalled: tally("stalled"), done: tally("done") },
      lanes: lanes.map((ask) => ask.id),
    };
  });

export const queueOf = (cards: ReadonlyArray<Card>, asks: ReadonlyArray<Ask>): ReadonlyArray<QueueEntry> =>
  sortCards(cards)
    .filter(
      (card) =>
        card.answerState === "open" &&
        (card.origin.kind === "seat" || asks.some((ask) => ask.cardId === card.id && ask.waitingOn === "captain")),
    )
    .map((card) => ({
      cardId: card.id,
      kind: card.origin.kind,
      sort: card.sort,
      askId: card.origin.kind === "fleet" ? card.origin.askRef : null,
      ledgerId: card.origin.kind === "fleet" ? card.origin.ledgerId : null,
      actionable: card.ledgerState === "current",
    }));

export const waitingOnCaptain = (queue: ReadonlyArray<QueueEntry>, cards: ReadonlyArray<Card>): number =>
  queue.filter(
    (entry) => entry.actionable && cards.some((card) => card.id === entry.cardId && card.answerState === "open" && card.ledgerState === "current"),
  ).length;
