import { describe, expect, it } from "vite-plus/test";

import { chordOf, COMMANDS, enterAction, escapeLevel, type EscapeState, resolveCommand } from "./shortcuts.ts";

const key = (name: string, mod = false, shift = false) => ({ key: name, mod, shift, alt: false });
const reading = { editable: false, composing: false, chat: true, overlay: false };
const typing = { ...reading, editable: true };
const enter = { shift: false, alt: false, mod: false, composing: false, repeat: false, openFence: false };
const nothing: EscapeState = {
  overlay: false,
  armed: false,
  offer: false,
  find: false,
  selection: false,
  quotes: false,
  leave: false,
};

describe("keyboard commands", () => {
  it("gives every chord to exactly one command", () => {
    const chords = COMMANDS.flatMap((command) => command.chords);
    expect(new Set(chords).size).toBe(chords.length);
  });

  it("names chords the same way whatever the case of the key", () => {
    expect(chordOf(key("k", true))).toBe("Mod+K");
    expect(chordOf(key("J", false, true))).toBe("Shift+J");
    expect(chordOf(key("/", true, true))).toBe("Mod+/");
  });

  it("never fires single-letter commands while the captain is typing", () => {
    for (const letter of ["j", "k", "r", "f", "c", "x", "i"]) {
      expect(resolveCommand(key(letter), typing)).toBeNull();
    }
    expect(resolveCommand(key("j"), reading)).toBe("next");
    expect(resolveCommand(key("r"), reading)).toBe("reply");
  });

  it("keeps the global and modified chords working while typing", () => {
    expect(resolveCommand(key("k", true), typing)).toBe("palette");
    expect(resolveCommand(key("f", true), typing)).toBe("find");
    expect(resolveCommand(key("a", true), typing)).toBeNull();
    expect(resolveCommand(key("a", true), reading)).toBe("select-all");
  });

  it("holds chat commands back outside a chat, under an overlay and during composition", () => {
    expect(resolveCommand(key("j"), { ...reading, chat: false })).toBeNull();
    expect(resolveCommand(key("f", true), { ...reading, overlay: true })).toBeNull();
    expect(resolveCommand(key("k", true), { ...reading, overlay: true })).toBe("palette");
    expect(resolveCommand(key("k", true), { ...reading, composing: true })).toBeNull();
  });
});

describe("the Enter key in the composer", () => {
  it("sends on Enter and adds a line with Shift or Alt", () => {
    expect(enterAction(enter)).toBe("send");
    expect(enterAction({ ...enter, shift: true })).toBe("newline");
    expect(enterAction({ ...enter, alt: true })).toBe("newline");
  });

  it("adds a line inside an open code fence unless Mod is held", () => {
    expect(enterAction({ ...enter, openFence: true })).toBe("newline");
    expect(enterAction({ ...enter, openFence: true, mod: true })).toBe("send");
  });

  it("never sends from a held key or from an input method's Enter", () => {
    expect(enterAction({ ...enter, repeat: true })).toBe("none");
    expect(enterAction({ ...enter, mod: true, repeat: true })).toBe("none");
    expect(enterAction({ ...enter, composing: true })).toBe("none");
  });
});

describe("the Escape key", () => {
  it("closes one layer at a time, nearest first", () => {
    expect(escapeLevel(nothing)).toBeNull();
    expect(escapeLevel({ ...nothing, leave: true, selection: true, find: true })).toBe("find");
    expect(escapeLevel({ ...nothing, selection: true, overlay: true, armed: true })).toBe("overlay");
    expect(escapeLevel({ ...nothing, quotes: true, leave: true })).toBe("quotes");
  });
});
