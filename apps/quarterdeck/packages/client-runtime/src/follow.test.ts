import { describe, expect, it } from "vite-plus/test";

import { type FollowEvent, FOLLOWING, type FollowState, reduceFollow } from "./follow.ts";

const run = (state: FollowState, ...events: ReadonlyArray<FollowEvent>): FollowState =>
  events.reduce((held, event) => reduceFollow(held, event).state, state);

describe("following the end of a thread", () => {
  it("lands a seat message at its top while following and keeps it there as it grows", () => {
    const arrived = reduceFollow(FOLLOWING, { t: "arrive", keys: ["m1"], own: false });
    expect(arrived.effect).toEqual({ t: "land", key: "m1" });
    expect(reduceFollow(arrived.state, { t: "grow" }).effect).toEqual({ t: "land", key: "m1" });
  });

  it("stops following once a long message has landed", () => {
    const landed = run(FOLLOWING, { t: "arrive", keys: ["m1"], own: false }, { t: "landed" });
    expect(landed.following).toBe(false);
    expect(reduceFollow(landed, { t: "grow" }).effect).toEqual({ t: "none" });
  });

  it("counts arrivals while the reader is up the thread and never moves the view", () => {
    const away = run(FOLLOWING, { t: "intent-up" }, { t: "scroll", atEnd: false, down: false });
    const first = reduceFollow(away, { t: "arrive", keys: ["m1", "m2"], own: false });
    const second = reduceFollow(first.state, { t: "arrive", keys: ["m3"], own: false });
    expect(first.effect).toEqual({ t: "none" });
    expect(second.state).toMatchObject({ unreadFrom: "m1", unreadCount: 3, following: false });
  });

  it("jumps to the first unread message at the top and clears the count", () => {
    const away = run(
      FOLLOWING,
      { t: "scroll", atEnd: false, down: false },
      { t: "arrive", keys: ["m1", "m2"], own: false },
    );
    const jumped = reduceFollow(away, { t: "jump-unread" });
    expect(jumped.effect).toEqual({ t: "top", key: "m1" });
    expect(jumped.state).toMatchObject({ unreadFrom: null, unreadCount: 0, following: false });
  });

  it("goes to the end on the reader's own message and on jump-end", () => {
    const away = run(FOLLOWING, { t: "scroll", atEnd: false, down: false });
    expect(reduceFollow(away, { t: "arrive", keys: ["c:1"], own: true })).toEqual({ state: FOLLOWING, effect: { t: "end" } });
    expect(reduceFollow(away, { t: "jump-end" })).toEqual({ state: FOLLOWING, effect: { t: "end" } });
  });

  it("follows again only after the reader has left the end and come back", () => {
    const intent = run(FOLLOWING, { t: "intent-up" });
    expect(run(intent, { t: "scroll", atEnd: true, down: false }).following).toBe(false);
    expect(run(intent, { t: "scroll", atEnd: true, down: true }).following).toBe(true);
    const left = run(intent, { t: "scroll", atEnd: false, down: false });
    expect(run(left, { t: "scroll", atEnd: true, down: false }).following).toBe(true);
  });
});
