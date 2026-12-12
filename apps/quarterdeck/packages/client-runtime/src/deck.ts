import type { Door } from "@quarterdeck/contracts";

export const ARM_MS = 5000;

export interface DeckState {
  readonly picked: string | null;
  readonly door: Door;
  readonly armedAt: number | null;
  readonly lapsed: boolean;
  readonly rev: number;
}

export type DeckEvent =
  | { readonly t: "pick"; readonly optionKey: string; readonly door: Door; readonly now: number }
  | { readonly t: "submit"; readonly now: number }
  | { readonly t: "tick"; readonly now: number }
  | { readonly t: "scroll" }
  | { readonly t: "rev"; readonly rev: number }
  | { readonly t: "clear" };

export interface DeckStep {
  readonly state: DeckState;
  readonly send: string | null;
}

export const restingDeck = (rev: number): DeckState => ({
  picked: null,
  door: "two_way",
  armedAt: null,
  lapsed: false,
  rev,
});

export const isArmed = (state: DeckState, now: number): boolean =>
  state.armedAt !== null && now - state.armedAt < ARM_MS;

export const reduceDeck = (state: DeckState, event: DeckEvent): DeckStep => {
  switch (event.t) {
    case "pick":
      return {
        state: { ...state, picked: event.optionKey, door: event.door, armedAt: null, lapsed: false },
        send: null,
      };
    case "submit": {
      if (state.picked === null) return { state, send: null };
      if (state.door === "two_way" || isArmed(state, event.now)) {
        return { state: { ...state, armedAt: null, lapsed: false }, send: state.picked };
      }
      return { state: { ...state, armedAt: event.now, lapsed: false }, send: null };
    }
    case "tick":
      return state.armedAt !== null && !isArmed(state, event.now)
        ? { state: { ...state, armedAt: null, lapsed: true }, send: null }
        : { state, send: null };
    case "scroll":
      return state.armedAt === null
        ? { state, send: null }
        : { state: { ...state, armedAt: null, lapsed: true }, send: null };
    case "rev":
      return event.rev === state.rev ? { state, send: null } : { state: restingDeck(event.rev), send: null };
    case "clear":
      return { state: restingDeck(state.rev), send: null };
  }
};
