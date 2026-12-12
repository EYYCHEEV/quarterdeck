import { describe, expect, it } from "vite-plus/test";
import { type Diagram, type DiagramNode, layoutMermaid } from "./mermaid.ts";

const must = (source: string): Diagram => {
  const diagram = layoutMermaid(source);
  if (diagram === null) throw new Error(`rejected: ${source}`);
  return diagram;
};

const node = (diagram: Diagram, id: string): DiagramNode => {
  const found = diagram.nodes.find((candidate) => candidate.id === id);
  if (found === undefined) throw new Error(`missing node: ${id}`);
  return found;
};

const box = (diagram: Diagram, id: string): ReadonlyArray<number> => {
  const found = node(diagram, id);
  return [found.x, found.y, found.w, found.h];
};

const points = (diagram: Diagram): ReadonlyArray<ReadonlyArray<readonly [number, number]>> =>
  diagram.edges.map((edge) => edge.points);

const expectedWidth = (found: DiagramNode): number =>
  Math.min(260, Math.max(72, found.label.length * 8 + 28)) + (found.shape === "diamond" ? 24 : 0);

const checkGeometry = (diagram: Diagram): void => {
  const numbers = [diagram.width, diagram.height];
  for (const found of diagram.nodes) {
    numbers.push(found.x, found.y, found.w, found.h);
    expect(found.x).toBeGreaterThanOrEqual(12);
    expect(found.y).toBeGreaterThanOrEqual(12);
    expect(found.x + found.w).toBeLessThanOrEqual(diagram.width - 12);
    expect(found.y + found.h).toBeLessThanOrEqual(diagram.height - 12);
    expect(found.w).toBe(expectedWidth(found));
    expect(found.h).toBe(found.shape === "diamond" ? 56 : 40);
  }
  for (const edge of diagram.edges) {
    expect(edge.points.length).toBe(2);
    for (const [x, y] of edge.points) {
      numbers.push(x, y);
      expect(x).toBeLessThanOrEqual(diagram.width);
      expect(y).toBeLessThanOrEqual(diagram.height);
    }
  }
  for (const value of numbers) {
    expect(Number.isInteger(value)).toBe(true);
    expect(value).toBeGreaterThanOrEqual(0);
  }
  diagram.nodes.forEach((a, k) => {
    for (const b of diagram.nodes.slice(k + 1)) {
      const apart = a.x + a.w <= b.x || b.x + b.w <= a.x || a.y + a.h <= b.y || b.y + b.h <= a.y;
      expect(apart).toBe(true);
    }
  });
};

const randomGraph = (seed: number, direction: string): string => {
  let state = seed;
  const next = (bound: number): number => {
    state = (state * 1103515245 + 12345) % 2147483648;
    return Math.floor((state / 2147483648) * bound);
  };
  const count = 2 + next(14);
  const lines = [`flowchart ${direction}`];
  for (let k = 0; k < count; k += 1) {
    const label = "Alba Dale Iris ".repeat(1 + next(3)).slice(0, 1 + next(40));
    const shape = next(4);
    if (shape === 0) lines.push(`n${k}`);
    else if (shape === 1) lines.push(`n${k}[${label}]`);
    else if (shape === 2) lines.push(`n${k}(${label})`);
    else lines.push(`n${k}{${label}}`);
  }
  for (let k = 0; k < count * 2; k += 1) {
    const from = next(count);
    const to = next(count);
    if (from !== to) lines.push(`n${from} ${next(2) === 0 ? "-->" : "---"} n${to}`);
  }
  return lines.join("\n");
};

describe("layoutMermaid header", () => {
  it("accepts graph and flowchart with TD, TB or LR", () => {
    for (const header of [
      "graph TD",
      "graph TB",
      "graph LR",
      "flowchart TD",
      "flowchart TB",
      "flowchart LR",
      "graph TD;",
      "flowchart   LR ;",
      "\n\n   graph TD   ",
    ]) {
      expect(layoutMermaid(`${header}\nAlba --> Dale`)).not.toBeNull();
    }
    expect(layoutMermaid("graph TD\r\nAlba --> Dale\r\n")).not.toBeNull();
  });

  it("rejects every other first line", () => {
    for (const source of [
      "",
      "   \n\n",
      "graph",
      "graph TD",
      "graph TD\n\n%% nothing here\n",
      "graph RL\nAlba --> Dale",
      "graph BT\nAlba --> Dale",
      "graph td\nAlba --> Dale",
      "graph Lr\nAlba --> Dale",
      "Graph TD\nAlba --> Dale",
      "FLOWCHART LR\nAlba --> Dale",
      "graphTD\nAlba --> Dale",
      "graph TD x\nAlba --> Dale",
      "graph TD LR\nAlba --> Dale",
      "Alba --> Dale",
      "%% note\ngraph TD\nAlba --> Dale",
      '%%{init: {"theme": "dark"}}%%\ngraph TD\nAlba --> Dale',
      ";graph TD\nAlba --> Dale",
      "sequenceDiagram\nAlba->>Dale: hi",
      "stateDiagram-v2\nAlba --> Dale",
      "pie title Iris",
    ]) {
      expect(layoutMermaid(source)).toBeNull();
    }
  });
});

describe("layoutMermaid statements", () => {
  it("declares nodes with shapes and labels", () => {
    const diagram = must("graph TD\nAlba\nd[Dale the first]\ni(Iris)\nq{Ready?}");
    expect(diagram.nodes.map(({ id, label, shape }) => ({ id, label, shape }))).toEqual([
      { id: "Alba", label: "Alba", shape: "rect" },
      { id: "d", label: "Dale the first", shape: "rect" },
      { id: "i", label: "Iris", shape: "round" },
      { id: "q", label: "Ready?", shape: "diamond" },
    ]);
    expect(diagram.edges).toEqual([]);
  });

  it("cleans labels", () => {
    const diagram = must(
      [
        "graph TD",
        'a["  <b>Iris</b>   says<br/>hi  "]',
        "b[]",
        'c{" "}',
        'd["Dale (lead) [x] {y}"]',
        "e(  Alba   and\tDale  )",
        "f[<i></i>]",
        "g[x < y]",
      ].join("\n"),
    );
    expect(diagram.nodes.map(({ label, shape }) => [label, shape])).toEqual([
      ["Iris says hi", "rect"],
      ["b", "rect"],
      ["c", "diamond"],
      ["Dale (lead) [x] {y}", "rect"],
      ["Alba and Dale", "round"],
      ["f", "rect"],
      ["x < y", "rect"],
    ]);
  });

  it("limits labels to 80 characters after cleanup", () => {
    expect(must(`graph TD\na[${"x".repeat(80)}]`).nodes.map((found) => found.label)).toEqual(["x".repeat(80)]);
    expect(must(`graph TD\na[<b>${"x".repeat(80)}</b>]`).nodes.map((found) => found.label.length)).toEqual([80]);
    expect(layoutMermaid(`graph TD\na[${"x".repeat(81)}]`)).toBeNull();
    expect(layoutMermaid(`graph TD\na --> b\nb -->|${"x".repeat(81)}| c`)).toBeNull();
    expect(layoutMermaid(`graph TD\na -- ${"x".repeat(81)} --> b`)).toBeNull();
  });

  it("lets a later labelled declaration override an earlier bare one", () => {
    const diagram = must("graph TD\na --> b\nb{Dale}\na[Alba]\na\nb --> a");
    expect(diagram.nodes.map(({ id, label, shape }) => [id, label, shape])).toEqual([
      ["a", "Alba", "rect"],
      ["b", "Dale", "diamond"],
    ]);
  });

  it("parses arrows, plain lines and edge labels", () => {
    const diagram = must(
      [
        "graph LR",
        "a --> b",
        "a --- c",
        "a -->|yes| d",
        "a -- maybe so --> e",
        "a -- plain --- f",
        'a -->|"quoted   <b>text</b>"| g',
        "a ---|tie| h",
        "a-->i",
      ].join("\n"),
    );
    expect(diagram.edges.map(({ from, to, label, arrow }) => [from, to, label, arrow])).toEqual([
      ["a", "b", "", true],
      ["a", "c", "", false],
      ["a", "d", "yes", true],
      ["a", "e", "maybe so", true],
      ["a", "f", "plain", false],
      ["a", "g", "quoted text", true],
      ["a", "h", "tie", false],
      ["a", "i", "", true],
    ]);
  });

  it("parses chains with inline declarations", () => {
    const diagram = must("graph TD\na[Start] --> b{Check} -->|yes| c(Done) --- d");
    expect(diagram.nodes.map(({ id, label, shape }) => [id, label, shape])).toEqual([
      ["a", "Start", "rect"],
      ["b", "Check", "diamond"],
      ["c", "Done", "round"],
      ["d", "d", "rect"],
    ]);
    expect(diagram.edges.map(({ from, to, label, arrow }) => [from, to, label, arrow])).toEqual([
      ["a", "b", "", true],
      ["b", "c", "yes", true],
      ["c", "d", "", false],
    ]);
  });

  it("separates statements with semicolons and ignores comments and blank lines", () => {
    const inline = must("graph TD; a --> b; b --> c;");
    expect(inline.nodes.map((found) => found.id)).toEqual(["a", "b", "c"]);
    expect(inline.edges.length).toBe(2);
    const commented = must("graph TD\n%% note; a --> zzz\n\n   \n  a --> b ;; \n%%another\n");
    expect(commented.nodes.map((found) => found.id)).toEqual(["a", "b"]);
  });

  it("accepts ids up to 32 characters", () => {
    expect(must(`graph TD\n${"a".repeat(32)} --> b_2`).nodes.map((found) => found.id)).toEqual(["a".repeat(32), "b_2"]);
    expect(layoutMermaid(`graph TD\n${"a".repeat(33)} --> b`)).toBeNull();
  });
});

describe("layoutMermaid strict rejections", () => {
  const banned = [
    "subgraph one\na --> b\nend",
    "subgraph one",
    "end",
    "a --> end",
    "click a callback",
    'click a href "https://example.test"',
    'click a call callback() "tip"',
    "style a fill:#f9f",
    "classDef big font-size:20px",
    "class a big",
    "linkStyle 0 stroke:#333",
    "direction LR",
    "a:::big --> b",
    "a[Alba]:::big",
    "a --> b:::big",
    "a & b --> c",
    "a --> b & c",
    "a ==> b",
    "a == text ==> b",
    "a -.-> b",
    "a -. text .-> b",
    '%%{init: {"theme": "dark"}}%%',
    "a --> b\n%%{init: {}}%%",
    "a[javascript:alert(1)]",
    'a["JavaScript:alert(1)"]',
    "%% javascript:alert(1)",
    "a ----> b",
    "a ---> b",
    "a --x b",
    "a --o b",
    "a <--> b",
    "a ~~~ b",
    "a -> b",
    "a - b",
    "a((Circle))",
    "a([Stadium])",
    "a[[Sub]]",
    "a{{Hex}}",
    "a[/Para/]",
    "a[\\Para\\]",
    "a>Flag]",
    "a@{ shape: rect }",
    "a --> a",
    "a[Alba] --> b --> b",
    "a b",
    "a[Alba] b",
    "1a --> b",
    "a-b --> c",
    "a -->",
    "--> b",
    "a --> b -->",
    "a -->|open b",
    "a -- --> b",
    "a --text--> b",
    "a[open",
    'a["open]',
    "a(open",
    "a{open",
    "a --> b %% trailing",
    "href",
    "a --> |spaced| b",
  ];

  for (const statement of banned) {
    it(`rejects ${JSON.stringify(statement)}`, () => {
      expect(layoutMermaid(`graph TD\nx --> y\n${statement}`)).toBeNull();
      expect(layoutMermaid(`flowchart LR\n${statement}\nx --> y`)).toBeNull();
    });
  }

  it("rejects more than 40 nodes", () => {
    const ids = Array.from({ length: 41 }, (_, k) => `n${k}`);
    expect(must(`graph TD\n${ids.slice(0, 40).join("\n")}`).nodes.length).toBe(40);
    expect(layoutMermaid(`graph TD\n${ids.join("\n")}`)).toBeNull();
    expect(must(`graph LR\n${ids.slice(0, 40).join(" --> ")}`).edges.length).toBe(39);
    expect(layoutMermaid(`graph LR\n${ids.join(" --> ")}`)).toBeNull();
  });

  it("rejects more than 80 edges", () => {
    expect(must(`graph TD\n${"a --> b\n".repeat(80)}`).edges.length).toBe(80);
    expect(layoutMermaid(`graph TD\n${"a --> b\n".repeat(81)}`)).toBeNull();
  });

  it("rejects sources longer than 8000 characters", () => {
    const base = "graph TD\na --> b\n%%";
    expect(layoutMermaid(base + "x".repeat(8000 - base.length))).not.toBeNull();
    expect(layoutMermaid(base + "x".repeat(8001 - base.length))).toBeNull();
  });

  it("never throws on malformed input", () => {
    for (const source of [
      "\u0000",
      "graph TD\n\u0000",
      "graph TD\n[",
      "graph TD\na[",
      "graph TD\na -->|",
      "graph TD\na --",
      "graph TD\na -- ",
      "graph TD\n-- x --> a",
      "graph TD\n;;;;",
      `graph TD\n${"a[".repeat(3000)}`,
      `graph TD\n${"<".repeat(7000)}`,
      `graph TD\na[${"<".repeat(7000)}]`,
      "graph TD\nconstructor --> toString",
      "graph TD\n__proto__ --> a",
    ]) {
      expect(() => layoutMermaid(source)).not.toThrow();
    }
    expect(must("graph TD\nconstructor --> toString").nodes.map((found) => found.id)).toEqual([
      "constructor",
      "toString",
    ]);
  });
});

describe("layoutMermaid geometry", () => {
  it("stacks layers downward for TD", () => {
    const diagram = must("graph TD\nAlba --> Dale");
    expect(diagram).toEqual({
      width: 96,
      height: 148,
      nodes: [
        { id: "Alba", label: "Alba", shape: "rect", x: 12, y: 12, w: 72, h: 40 },
        { id: "Dale", label: "Dale", shape: "rect", x: 12, y: 96, w: 72, h: 40 },
      ],
      edges: [
        {
          from: "Alba",
          to: "Dale",
          label: "",
          arrow: true,
          points: [
            [48, 52],
            [48, 96],
          ],
        },
      ],
    });
    expect(must("flowchart TB\nAlba --> Dale")).toEqual(diagram);
  });

  it("lays layers left to right for LR", () => {
    expect(must("flowchart LR\nAlba --> Dale")).toEqual({
      width: 224,
      height: 64,
      nodes: [
        { id: "Alba", label: "Alba", shape: "rect", x: 12, y: 12, w: 72, h: 40 },
        { id: "Dale", label: "Dale", shape: "rect", x: 140, y: 12, w: 72, h: 40 },
      ],
      edges: [
        {
          from: "Alba",
          to: "Dale",
          label: "",
          arrow: true,
          points: [
            [84, 32],
            [140, 32],
          ],
        },
      ],
    });
  });

  it("centers each TD layer and keeps a 28 gap between siblings", () => {
    const diagram = must("graph TD\nAlba --> Dale\nAlba --> Iris");
    expect([diagram.width, diagram.height]).toEqual([196, 148]);
    expect(box(diagram, "Alba")).toEqual([62, 12, 72, 40]);
    expect(box(diagram, "Dale")).toEqual([12, 96, 72, 40]);
    expect(box(diagram, "Iris")).toEqual([112, 96, 72, 40]);
    expect(points(diagram)).toEqual([
      [
        [98, 52],
        [48, 96],
      ],
      [
        [98, 52],
        [148, 96],
      ],
    ]);
  });

  it("centers each LR layer and keeps a 20 gap between siblings", () => {
    const diagram = must("graph LR\nAlba --> Dale\nAlba --> Iris");
    expect([diagram.width, diagram.height]).toEqual([224, 124]);
    expect(box(diagram, "Alba")).toEqual([12, 42, 72, 40]);
    expect(box(diagram, "Dale")).toEqual([140, 12, 72, 40]);
    expect(box(diagram, "Iris")).toEqual([140, 72, 72, 40]);
    expect(points(diagram)).toEqual([
      [
        [84, 62],
        [140, 32],
      ],
      [
        [84, 62],
        [140, 92],
      ],
    ]);
  });

  it("sizes nodes from their labels and shapes", () => {
    const diagram = must(`graph TD\na[Start here]\nb(Round one)\nc{Check?}\nd[${"L".repeat(40)}]\ne{${"L".repeat(40)}}`);
    expect(diagram.nodes.map((found) => [found.w, found.h])).toEqual([
      [108, 40],
      [100, 40],
      [100, 56],
      [260, 40],
      [284, 56],
    ]);
  });

  it("aligns mixed heights inside a layer", () => {
    const diagram = must("graph TD\na --> b{Dale}\na --> c[Iris]\nb --> d");
    expect([diagram.width, diagram.height]).toEqual([220, 248]);
    expect(box(diagram, "a")).toEqual([74, 12, 72, 40]);
    expect(box(diagram, "b")).toEqual([12, 96, 96, 56]);
    expect(box(diagram, "c")).toEqual([136, 104, 72, 40]);
    expect(box(diagram, "d")).toEqual([74, 196, 72, 40]);
    const wide = must("graph LR\na --> b{Dale}\na --> c[Iris]");
    expect(box(wide, "b")).toEqual([140, 12, 96, 56]);
    expect(box(wide, "c")).toEqual([152, 88, 72, 40]);
    expect([wide.width, wide.height]).toEqual([248, 140]);
  });

  it("uses longest-path layering", () => {
    const diagram = must("graph TD\na --> b\na --> c\nb --> d\nc --> d\na --> d");
    expect(diagram.nodes.map((found) => [found.id, found.y])).toEqual([
      ["a", 12],
      ["b", 96],
      ["c", 96],
      ["d", 180],
    ]);
    expect(node(diagram, "b").x).toBeLessThan(node(diagram, "c").x);
  });

  it("orders a layer by first appearance and layers late sources first", () => {
    const fan = must("graph TD\nroot --> z\nroot --> y\nroot --> x");
    expect(["z", "y", "x"].map((id) => node(fan, id).x)).toEqual([12, 112, 212]);
    const late = must("graph TD\nb --> c\na --> b");
    expect(late.nodes.map((found) => [found.id, found.y])).toEqual([
      ["b", 96],
      ["c", 180],
      ["a", 12],
    ]);
  });

  it("breaks cycles and routes back edges along the right side for TD", () => {
    const diagram = must("graph TD\na --> b\nb --> c\nc --> a");
    expect(diagram.nodes.map((found) => [found.id, found.x, found.y])).toEqual([
      ["a", 12, 12],
      ["b", 12, 96],
      ["c", 12, 180],
    ]);
    expect(points(diagram)).toEqual([
      [
        [48, 52],
        [48, 96],
      ],
      [
        [48, 136],
        [48, 180],
      ],
      [
        [84, 200],
        [84, 32],
      ],
    ]);
  });

  it("routes back edges along the bottom for LR", () => {
    const diagram = must("graph LR\na --> b\nb --> a");
    expect(diagram.nodes.map((found) => [found.id, found.x, found.y])).toEqual([
      ["a", 12, 12],
      ["b", 140, 12],
    ]);
    expect(points(diagram)).toEqual([
      [
        [84, 32],
        [140, 32],
      ],
      [
        [176, 52],
        [48, 52],
      ],
    ]);
  });

  it("handles cycles that do not include the first node", () => {
    const diagram = must("graph TD\nstart --> a\na --> b\nb --> c\nc --> a\nc --> done\ndone --> start");
    expect(diagram.nodes.map((found) => [found.id, found.y])).toEqual([
      ["start", 12],
      ["a", 96],
      ["b", 180],
      ["c", 264],
      ["done", 348],
    ]);
    checkGeometry(diagram);
  });

  it("keeps nodes apart, in bounds and on integer coordinates", () => {
    const sources = [
      "graph TD\nAlba",
      "graph LR\nAlba",
      "graph TD\nAlba\nDale\nIris",
      "graph LR\nAlba\nDale\nIris",
      "graph TD\na{Alba} --> b{Dale}\na --> c(Iris)\nb --> d\nc --> d\nd --> a",
      "graph LR\na{Alba} --> b{Dale}\na --> c(Iris)\nb --> d\nc --> d\nd --> a",
      `graph TD\n${Array.from({ length: 40 }, (_, k) => `n${k}{Dale ${k}}`).join("\n")}`,
      `graph LR\n${Array.from({ length: 40 }, (_, k) => `n${k}[${"Iris ".repeat(k % 17)}]`).join(" --> ")}`,
      `graph TD\n${Array.from({ length: 39 }, (_, k) => `hub --> n${k}`).join("\n")}`,
      `graph LR\n${Array.from({ length: 39 }, (_, k) => `n${k} --> hub`).join("\n")}`,
      `graph TD\n${Array.from({ length: 40 }, (_, k) => `n${k} --> n${(k + 1) % 40}\nn${k} --- n${(k + 7) % 40}`).join("\n")}`,
    ];
    for (const seed of [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]) {
      sources.push(randomGraph(seed, "TD"), randomGraph(seed, "TB"), randomGraph(seed * 31, "LR"));
    }
    for (const source of sources) checkGeometry(must(source));
  });

  it("anchors forward edges on facing sides and other edges on one side", () => {
    for (const seed of [21, 22, 23, 24, 25, 26]) {
      const down = must(randomGraph(seed, "TD"));
      for (const edge of down.edges) {
        const from = node(down, edge.from);
        const to = node(down, edge.to);
        const forward = [
          [from.x + from.w / 2, from.y + from.h],
          [to.x + to.w / 2, to.y],
        ];
        const side = [
          [from.x + from.w, from.y + from.h / 2],
          [to.x + to.w, to.y + to.h / 2],
        ];
        expect(edge.points).toEqual(from.y + from.h < to.y ? forward : side);
      }
      const across = must(randomGraph(seed, "LR"));
      for (const edge of across.edges) {
        const from = node(across, edge.from);
        const to = node(across, edge.to);
        const forward = [
          [from.x + from.w, from.y + from.h / 2],
          [to.x, to.y + to.h / 2],
        ];
        const side = [
          [from.x + from.w / 2, from.y + from.h],
          [to.x + to.w / 2, to.y + to.h],
        ];
        expect(edge.points).toEqual(from.x + from.w < to.x ? forward : side);
      }
    }
  });
});
