import { afterEach, beforeEach, describe, expect, type Mock, spyOn, test } from "bun:test";
import { existsSync, mkdtempSync, readFileSync, readdirSync, rmSync, statSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import draftProbe, { writeDraftSnapshot, type DraftProbeApi, type DraftProbeContext } from "./test/draft-probe";

type Handler = Parameters<DraftProbeApi["on"]>[1];

const MULTILINE = "erste Zeile\nzweite Zeile: äöü ß\n第三行 🚢";

class ManualContext implements DraftProbeContext {
  readonly delays: number[] = [];
  readonly uiTouched: string[] = [];
  readonly ui: DraftProbeContext["ui"];
  agent?: { kind: "main" | "sub" };
  draft = "";
  private pending: Array<() => void> = [];

  constructor() {
    const editor = {
      getEditorText: () => this.draft,
      setEditorText: (text: string) => {
        this.draft = text;
      },
      pasteToEditor: (text: string) => {
        this.draft += text;
      },
    };
    this.ui = new Proxy(editor, {
      get: (inner, key) => {
        this.uiTouched.push(String(key));
        return Reflect.get(inner, key, inner);
      },
    });
  }

  get armed() {
    return this.pending.length;
  }

  setTimeout(callback: () => void, delay: number) {
    this.delays.push(delay);
    this.pending.push(callback);
    return this.delays.length;
  }

  fire() {
    for (const callback of this.pending.splice(0)) callback();
  }
}

class ManualPi implements DraftProbeApi {
  readonly handlers = new Map<string, Handler[]>();

  on(name: string, handler: Handler) {
    this.handlers.set(name, [...(this.handlers.get(name) ?? []), handler]);
  }

  emit(name: string, context: DraftProbeContext) {
    for (const handler of this.handlers.get(name) ?? []) handler({}, context);
  }
}

describe("draft probe", () => {
  let folder = "";
  let path = "";
  let clock = 0;
  let savedPath: string | undefined;
  let now: Mock<typeof Date.now>;

  const started = (kind?: "main" | "sub") => {
    const pi = new ManualPi();
    const context = new ManualContext();
    if (kind) context.agent = { kind };
    draftProbe(pi);
    return { pi, context };
  };

  beforeEach(() => {
    folder = mkdtempSync(join(tmpdir(), "qd-draft-probe-"));
    path = join(folder, "omp-draft.json");
    clock = 1_765_000_000_000;
    savedPath = process.env.QD_SMOKE_DRAFT_FILE;
    process.env.QD_SMOKE_DRAFT_FILE = path;
    now = spyOn(Date, "now").mockImplementation(() => clock);
  });

  afterEach(() => {
    now.mockRestore();
    if (savedPath === undefined) delete process.env.QD_SMOKE_DRAFT_FILE;
    else process.env.QD_SMOKE_DRAFT_FILE = savedPath;
    rmSync(folder, { recursive: true, force: true });
  });

  test("the snapshot is one JSON line holding the time and the whole multiline non-ASCII draft", () => {
    const { pi, context } = started("main");
    context.draft = MULTILINE;
    pi.emit("session_start", context);
    const expected = '{"at_unix_ms":1765000000000,"draft":"erste Zeile\\nzweite Zeile: äöü ß\\n第三行 🚢"}\n';
    expect(readFileSync(path).equals(Buffer.from(expected, "utf8"))).toBe(true);
    expect(statSync(path).mode & 0o777).toBe(0o600);
    expect(readdirSync(folder)).toEqual(["omp-draft.json"]);
  });

  test("a trailing space kept, lost or gained gives three different files that read back exactly", () => {
    const kept = `${MULTILINE} `;
    const drafts = [kept, MULTILINE, `${kept} `];
    const files = drafts.map((draft, index) => {
      const target = join(folder, `draft-${index}.json`);
      writeDraftSnapshot(target, draft, clock);
      return readFileSync(target, "utf8");
    });
    expect(files).toEqual(drafts.map((draft) => `{"at_unix_ms":1765000000000,"draft":${JSON.stringify(draft)}}\n`));
    expect(new Set(files).size).toBe(3);
    expect(files.map((file) => JSON.parse(file).draft)).toEqual(drafts);
  });

  test("a lone surrogate is escaped in the file and reads back as the same string", () => {
    const { pi, context } = started();
    context.draft = "a\ud800b";
    pi.emit("session_start", context);
    const bytes = readFileSync(path);
    const text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
    expect(text).toBe('{"at_unix_ms":1765000000000,"draft":"a\\ud800b"}\n');
    expect(JSON.parse(text).draft).toBe("a\ud800b");
  });

  test("a later snapshot follows a changed draft, one 200 ms timer at a time", () => {
    const { pi, context } = started("main");
    pi.emit("session_start", context);
    expect(JSON.parse(readFileSync(path, "utf8"))).toEqual({ at_unix_ms: 1_765_000_000_000, draft: "" });
    expect(context.armed).toBe(1);
    context.draft = "typed by a person ";
    clock += 200;
    context.fire();
    expect(JSON.parse(readFileSync(path, "utf8"))).toEqual({ at_unix_ms: 1_765_000_000_200, draft: "typed by a person " });
    context.draft = "typed by a person";
    clock += 200;
    context.fire();
    expect(JSON.parse(readFileSync(path, "utf8"))).toEqual({ at_unix_ms: 1_765_000_000_400, draft: "typed by a person" });
    expect(context.armed).toBe(1);
    expect(context.delays).toEqual([200, 200, 200]);
  });

  test("a second session_start leaves one timer chain", () => {
    const { pi, context } = started("main");
    pi.emit("session_start", context);
    pi.emit("session_start", context);
    expect(context.armed).toBe(2);
    context.fire();
    expect(context.armed).toBe(1);
  });

  test("nothing is written or armed without QD_SMOKE_DRAFT_FILE", () => {
    delete process.env.QD_SMOKE_DRAFT_FILE;
    const { pi, context } = started("main");
    pi.emit("session_start", context);
    expect(pi.handlers.size).toBe(0);
    expect(readdirSync(folder)).toEqual([]);
    expect(context.armed).toBe(0);
    expect(context.uiTouched).toEqual([]);
  });

  test("nothing is written or armed for a subagent", () => {
    const { pi, context } = started("sub");
    context.draft = MULTILINE;
    pi.emit("session_start", context);
    expect(existsSync(path)).toBe(false);
    expect(readdirSync(folder)).toEqual([]);
    expect(context.armed).toBe(0);
    expect(context.uiTouched).toEqual([]);
  });

  test("no timer is armed and no snapshot is taken after session_shutdown", () => {
    const { pi, context } = started("main");
    context.draft = "before shutdown";
    pi.emit("session_start", context);
    const before = readFileSync(path, "utf8");
    pi.emit("session_shutdown", context);
    context.draft = "after shutdown";
    clock += 200;
    context.fire();
    expect(context.armed).toBe(0);
    expect(context.delays).toEqual([200]);
    expect(readFileSync(path, "utf8")).toBe(before);
  });

  test("the probe reads the composer and never writes to it", () => {
    const { pi, context } = started("main");
    context.draft = MULTILINE;
    pi.emit("session_start", context);
    context.fire();
    context.fire();
    pi.emit("session_shutdown", context);
    expect(new Set(context.uiTouched)).toEqual(new Set(["getEditorText"]));
    expect(context.uiTouched).toHaveLength(3);
    expect(context.draft).toBe(MULTILINE);
  });
});
