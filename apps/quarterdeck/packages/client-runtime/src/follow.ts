export const REARM_PX = 40;
export const PILL_DELAY_MS = 150;

export interface FollowState {
  readonly following: boolean;
  readonly left: boolean;
  readonly unreadFrom: string | null;
  readonly unreadCount: number;
  readonly landKey: string | null;
}

export type FollowEvent =
  | { readonly t: "intent-up" }
  | { readonly t: "scroll"; readonly atEnd: boolean; readonly down: boolean }
  | { readonly t: "arrive"; readonly keys: ReadonlyArray<string>; readonly own: boolean }
  | { readonly t: "grow" }
  | { readonly t: "landed" }
  | { readonly t: "jump-unread" }
  | { readonly t: "jump-end" };

export type FollowEffect =
  | { readonly t: "none" }
  | { readonly t: "end" }
  | { readonly t: "land"; readonly key: string }
  | { readonly t: "top"; readonly key: string };

export interface FollowStep {
  readonly state: FollowState;
  readonly effect: FollowEffect;
}

export const FOLLOWING: FollowState = {
  following: true,
  left: false,
  unreadFrom: null,
  unreadCount: 0,
  landKey: null,
};

const NONE: FollowEffect = { t: "none" };
const END: FollowEffect = { t: "end" };

export const reduceFollow = (state: FollowState, event: FollowEvent): FollowStep => {
  switch (event.t) {
    case "intent-up":
      return state.following
        ? { state: { ...state, following: false, left: false, landKey: null }, effect: NONE }
        : { state, effect: NONE };
    case "scroll": {
      if (!event.atEnd) {
        return state.following || !state.left
          ? { state: { ...state, following: false, left: true, landKey: null }, effect: NONE }
          : { state, effect: NONE };
      }
      if (state.following) return { state, effect: NONE };
      return state.left || event.down ? { state: FOLLOWING, effect: NONE } : { state, effect: NONE };
    }
    case "arrive": {
      const first = event.keys[0];
      if (first === undefined) return { state, effect: NONE };
      if (event.own) return { state: FOLLOWING, effect: END };
      if (state.following) {
        return { state: { ...state, landKey: first }, effect: { t: "land", key: first } };
      }
      return {
        state: {
          ...state,
          unreadFrom: state.unreadFrom ?? first,
          unreadCount: state.unreadCount + event.keys.length,
        },
        effect: NONE,
      };
    }
    case "grow":
      if (!state.following) return { state, effect: NONE };
      return { state, effect: state.landKey === null ? END : { t: "land", key: state.landKey } };
    case "landed":
      return { state: { ...state, following: false, left: true, landKey: null }, effect: NONE };
    case "jump-unread": {
      if (state.unreadFrom === null) return { state: FOLLOWING, effect: END };
      return {
        state: { ...state, following: false, left: true, unreadFrom: null, unreadCount: 0, landKey: null },
        effect: { t: "top", key: state.unreadFrom },
      };
    }
    case "jump-end":
      return { state: FOLLOWING, effect: END };
  }
};
