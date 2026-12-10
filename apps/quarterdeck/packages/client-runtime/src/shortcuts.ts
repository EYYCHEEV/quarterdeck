export type CommandId =
  | "palette"
  | "help"
  | "settings"
  | "rail"
  | "find"
  | "compose"
  | "next"
  | "prev"
  | "extend-next"
  | "extend-prev"
  | "reply"
  | "forward"
  | "copy"
  | "select"
  | "select-all";

export type CommandScope = "global" | "chat" | "not-typing";

export interface Command {
  readonly id: CommandId;
  readonly chords: ReadonlyArray<string>;
  readonly scope: CommandScope;
  readonly label: string;
}

export interface KeyInput {
  readonly key: string;
  readonly mod: boolean;
  readonly shift: boolean;
  readonly alt: boolean;
}

export interface KeyContext {
  readonly editable: boolean;
  readonly composing: boolean;
  readonly chat: boolean;
  readonly overlay: boolean;
}

export const COMMANDS: ReadonlyArray<Command> = [
  { id: "palette", chords: ["Mod+K"], scope: "global", label: "Search seats, dockets and screens" },
  { id: "help", chords: ["Mod+/"], scope: "global", label: "Show shortcuts" },
  { id: "settings", chords: ["Mod+,"], scope: "global", label: "Open Settings" },
  { id: "rail", chords: ["Mod+B"], scope: "global", label: "Open or close the rail drawer" },
  { id: "find", chords: ["Mod+F"], scope: "chat", label: "Find in this chat" },
  { id: "compose", chords: ["I", "Mod+L"], scope: "chat", label: "Write a message" },
  { id: "next", chords: ["J"], scope: "not-typing", label: "Next message" },
  { id: "prev", chords: ["K"], scope: "not-typing", label: "Previous message" },
  { id: "extend-next", chords: ["Shift+J"], scope: "not-typing", label: "Extend selection down" },
  { id: "extend-prev", chords: ["Shift+K"], scope: "not-typing", label: "Extend selection up" },
  { id: "reply", chords: ["R"], scope: "not-typing", label: "Reply with a quote" },
  { id: "forward", chords: ["F"], scope: "not-typing", label: "Forward" },
  { id: "copy", chords: ["C"], scope: "not-typing", label: "Copy" },
  { id: "select", chords: ["X"], scope: "not-typing", label: "Select or unselect" },
  { id: "select-all", chords: ["Mod+A"], scope: "not-typing", label: "Select every message" },
];

export const chordOf = (input: KeyInput): string => {
  const key = input.key.length === 1 ? input.key.toUpperCase() : input.key;
  const bare = key.length === 1 && key.toLowerCase() === key.toUpperCase();
  return `${input.mod ? "Mod+" : ""}${input.alt ? "Alt+" : ""}${input.shift && !bare ? "Shift+" : ""}${key}`;
};

export const resolveCommand = (input: KeyInput, context: KeyContext): CommandId | null => {
  if (context.composing) return null;
  const chord = chordOf(input);
  const command = COMMANDS.find((item) => item.chords.includes(chord));
  if (command === undefined) return null;
  if (command.scope === "global") return command.id;
  if (!context.chat || context.overlay) return null;
  if (command.scope === "chat") {
    return input.mod || !context.editable ? command.id : null;
  }
  return context.editable ? null : command.id;
};

export interface EnterInput {
  readonly shift: boolean;
  readonly alt: boolean;
  readonly mod: boolean;
  readonly composing: boolean;
  readonly repeat: boolean;
  readonly openFence: boolean;
}

export const enterAction = (input: EnterInput): "send" | "newline" | "none" => {
  if (input.composing) return "none";
  if (input.mod) return input.repeat ? "none" : "send";
  if (input.shift || input.alt || input.openFence) return "newline";
  return input.repeat ? "none" : "send";
};

export const ESCAPE_ORDER = ["overlay", "armed", "offer", "find", "selection", "quotes", "leave"] as const;
export type EscapeLevel = (typeof ESCAPE_ORDER)[number];
export type EscapeState = Readonly<Record<EscapeLevel, boolean>>;

export const escapeLevel = (state: EscapeState): EscapeLevel | null =>
  ESCAPE_ORDER.find((level) => state[level]) ?? null;
