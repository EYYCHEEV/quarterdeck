import { describe, expect, it } from "vite-plus/test";
import { type Block, type Inline, hasOpenFence, parseMarkdown, plainText } from "./markdown.ts";

const text = (value: string): Inline => ({ t: "text", text: value });
const code = (value: string): Inline => ({ t: "code", text: value });
const strong = (...kids: Inline[]): Inline => ({ t: "strong", kids });
const em = (...kids: Inline[]): Inline => ({ t: "em", kids });
const link = (href: string, ...kids: Inline[]): Inline => ({ t: "link", href, kids });
const mention = (name: string): Inline => ({ t: "mention", name });
const br: Inline = { t: "br" };
const p = (...kids: Inline[]): Block => ({ t: "p", kids });
const quote = (...kids: Block[]): Block => ({ t: "quote", kids });
const list = (ordered: boolean, ...items: Inline[][]): Block => ({ t: "list", ordered, items });

const inlineDepth = (kids: ReadonlyArray<Inline>): number =>
  kids.reduce((deepest, kid) => Math.max(deepest, "kids" in kid ? 1 + inlineDepth(kid.kids) : 0), 0);

const elapsed = (run: () => unknown): number => {
  const start = performance.now();
  run();
  return performance.now() - start;
};

describe("parseMarkdown input handling", () => {
  it("normalizes CRLF and lone CR to newlines", () => {
    expect(parseMarkdown("Alba\r\nDale\rIris")).toEqual([p(text("Alba"), br, text("Dale"), br, text("Iris"))]);
    expect(parseMarkdown("Alba\r\n\r\nDale")).toEqual([p(text("Alba")), p(text("Dale"))]);
  });

  it("parses only the first 200000 characters", () => {
    const blocks = parseMarkdown(`${"x".repeat(200000)}Iris`);
    expect(blocks).toEqual([p(text("x".repeat(200000)))]);
  });

  it("applies the length limit after newline normalization", () => {
    const visible = plainText(parseMarkdown(`${"a\r\n".repeat(100000)}Iris`));
    expect(visible.length).toBe(199999);
    expect(visible.includes("Iris")).toBe(false);
  });

  it("returns no blocks for empty or blank input", () => {
    expect(parseMarkdown("")).toEqual([]);
    expect(parseMarkdown("   \n\n\t\n")).toEqual([]);
  });
});

describe("parseMarkdown blocks", () => {
  it("parses fenced code with a lowercased language", () => {
    expect(parseMarkdown("```TS\nconst a = 1;\n```")).toEqual([{ t: "code", lang: "ts", text: "const a = 1;" }]);
    expect(parseMarkdown("~~~\nplain\n~~~")).toEqual([{ t: "code", lang: "", text: "plain" }]);
    expect(parseMarkdown("```js title=x\na\n\nb\n```")).toEqual([{ t: "code", lang: "js", text: "a\n\nb" }]);
  });

  it("keeps fenced code literal", () => {
    const body = "<script>alert(1)</script>\n**Alba** [x](javascript:alert(1)) @Dale\n> # not a heading";
    expect(parseMarkdown(`\`\`\`html\n${body}\n\`\`\``)).toEqual([{ t: "code", lang: "html", text: body }]);
  });

  it("runs an unclosed fence to the end of input", () => {
    expect(parseMarkdown("Alba\n```py\nprint(1)\n\nprint(2)")).toEqual([
      p(text("Alba")),
      { t: "code", lang: "py", text: "print(1)\n\nprint(2)" },
    ]);
  });

  it("closes a fence only with the same marker of at least the same length", () => {
    expect(parseMarkdown("````\n```\ninner\n```\n````\nDale")).toEqual([
      { t: "code", lang: "", text: "```\ninner\n```" },
      p(text("Dale")),
    ]);
    expect(parseMarkdown("```\na\n~~~\nb\n```")).toEqual([{ t: "code", lang: "", text: "a\n~~~\nb" }]);
    expect(parseMarkdown("```\na\n`````\nDale")).toEqual([{ t: "code", lang: "", text: "a" }, p(text("Dale"))]);
  });

  it("yields a mermaid block for the mermaid language in any case", () => {
    expect(parseMarkdown("```Mermaid\ngraph TD\nAlba --> Dale\n```")).toEqual([
      { t: "mermaid", text: "graph TD\nAlba --> Dale" },
    ]);
    expect(parseMarkdown("~~~MERMAID\ngraph LR\n~~~")).toEqual([{ t: "mermaid", text: "graph LR" }]);
    expect(parseMarkdown("```mermaidx\ngraph LR\n```")).toEqual([{ t: "code", lang: "mermaidx", text: "graph LR" }]);
  });

  it("drops an empty fence and treats inline triple backticks as a code span", () => {
    expect(parseMarkdown("```\n```")).toEqual([]);
    expect(parseMarkdown("```a`b```")).toEqual([p(code("a`b"))]);
  });

  it("parses ATX headings and clamps deeper levels to 3", () => {
    expect(parseMarkdown("# Alba\n## Dale\n### Iris\n##### Deep")).toEqual([
      { t: "h", level: 1, kids: [text("Alba")] },
      { t: "h", level: 2, kids: [text("Dale")] },
      { t: "h", level: 3, kids: [text("Iris")] },
      { t: "h", level: 3, kids: [text("Deep")] },
    ]);
  });

  it("handles heading edge cases", () => {
    expect(parseMarkdown("#Alba")).toEqual([p(text("#Alba"))]);
    expect(parseMarkdown("## Alba ##")).toEqual([{ t: "h", level: 2, kids: [text("Alba")] }]);
    expect(parseMarkdown("# C#")).toEqual([{ t: "h", level: 1, kids: [text("C#")] }]);
    expect(parseMarkdown("#")).toEqual([]);
    expect(parseMarkdown("# **Alba** `x`")).toEqual([
      { t: "h", level: 1, kids: [strong(text("Alba")), text(" "), code("x")] },
    ]);
  });

  it("parses block quotes recursively", () => {
    expect(parseMarkdown("> Alba\n> Dale")).toEqual([quote(p(text("Alba"), br, text("Dale")))]);
    expect(parseMarkdown("> # Iris\n>\n> - a\n> - b\nDale")).toEqual([
      quote({ t: "h", level: 1, kids: [text("Iris")] }, list(false, [text("a")], [text("b")])),
      p(text("Dale")),
    ]);
    expect(parseMarkdown("> > Dale")).toEqual([quote(quote(p(text("Dale"))))]);
    expect(parseMarkdown("> ```\n> x < y\n> ```")).toEqual([quote({ t: "code", lang: "", text: "x < y" })]);
  });

  it("caps quote nesting at 4 and turns deeper content into paragraphs", () => {
    const capped = [quote(quote(quote(quote(p(text("Iris"))))))];
    expect(parseMarkdown("> > > > Iris")).toEqual(capped);
    expect(parseMarkdown("> > > > > Iris")).toEqual(capped);
    expect(parseMarkdown(`${">".repeat(50)} Iris`)).toEqual(capped);
    expect(parseMarkdown("> > > > > # Iris")).toEqual([quote(quote(quote(quote(p(text("# Iris"))))))]);
  });

  it("parses unordered and ordered lists", () => {
    expect(parseMarkdown("- Alba\n* Dale\n+ Iris")).toEqual([
      list(false, [text("Alba")], [text("Dale")], [text("Iris")]),
    ]);
    expect(parseMarkdown("1. Alba\n2) Dale")).toEqual([list(true, [text("Alba")], [text("Dale")])]);
    expect(parseMarkdown("-Alba\n1.Dale")).toEqual([p(text("-Alba"), br, text("1.Dale"))]);
  });

  it("flattens nested items into the same list", () => {
    expect(parseMarkdown("- Alba\n  - Dale\n    1. Iris\n- end")).toEqual([
      list(false, [text("Alba")], [text("Dale")], [text("Iris")], [text("end")]),
    ]);
  });

  it("splits lists when the kind changes at the same indent", () => {
    expect(parseMarkdown("- Alba\n1. Dale")).toEqual([list(false, [text("Alba")]), list(true, [text("Dale")])]);
  });

  it("handles list continuation lines, blank lines and inline content", () => {
    expect(parseMarkdown("- Alba\n  more\n- Dale")).toEqual([
      list(false, [text("Alba"), br, text("more")], [text("Dale")]),
    ]);
    expect(parseMarkdown("- Alba\n\n- Dale\n\nIris")).toEqual([
      list(false, [text("Alba")], [text("Dale")]),
      p(text("Iris")),
    ]);
    expect(parseMarkdown("- **Alba** @Dale\n# Iris")).toEqual([
      list(false, [strong(text("Alba")), text(" "), mention("Dale")]),
      { t: "h", level: 1, kids: [text("Iris")] },
    ]);
  });

  it("parses horizontal rules", () => {
    for (const source of ["---", "***", "___", "- - -", "-----", "  ***  "]) {
      expect(parseMarkdown(source)).toEqual([{ t: "rule" }]);
    }
    expect(parseMarkdown("Alba\n---\nDale")).toEqual([p(text("Alba")), { t: "rule" }, p(text("Dale"))]);
    expect(parseMarkdown("--")).toEqual([p(text("--"))]);
  });

  it("joins consecutive lines into one paragraph with br inlines", () => {
    expect(parseMarkdown("Alba\nDale\n\n  Iris  ")).toEqual([p(text("Alba"), br, text("Dale")), p(text("Iris"))]);
  });
});

describe("parseMarkdown inlines", () => {
  it("keeps code span content literal", () => {
    expect(parseMarkdown("use `a*b*` and `<b>` or `[x](javascript:1)`")).toEqual([
      p(text("use "), code("a*b*"), text(" and "), code("<b>"), text(" or "), code("[x](javascript:1)")),
    ]);
    expect(parseMarkdown("``a ` b``")).toEqual([p(code("a ` b"))]);
    expect(parseMarkdown("a ` b")).toEqual([p(text("a ` b"))]);
  });

  it("parses strong and em with both markers", () => {
    expect(parseMarkdown("**Alba** and __Dale__")).toEqual([
      p(strong(text("Alba")), text(" and "), strong(text("Dale"))),
    ]);
    expect(parseMarkdown("*Alba* and _Dale_")).toEqual([p(em(text("Alba")), text(" and "), em(text("Dale")))]);
    expect(parseMarkdown("**Alba *Dale* Iris**")).toEqual([
      p(strong(text("Alba "), em(text("Dale")), text(" Iris"))),
    ]);
    expect(parseMarkdown("***Alba***")).toEqual([p(em(strong(text("Alba"))))]);
    expect(parseMarkdown("**Alba*Dale*Iris**")).toEqual([
      p(strong(text("Alba"), em(text("Dale")), text("Iris"))),
    ]);
    expect(parseMarkdown("*Alba**Dale**Iris*")).toEqual([
      p(em(text("Alba"), strong(text("Dale")), text("Iris"))),
    ]);
    expect(parseMarkdown("*Alba **Dale** Iris* and _Alba_Dale_")).toEqual([
      p(em(text("Alba "), strong(text("Dale")), text(" Iris")), text(" and "), em(text("Alba_Dale"))),
    ]);
  });

  it("leaves unmatched or intraword underscore markers as text", () => {
    expect(parseMarkdown("call snake_case_name and a_b_c")).toEqual([p(text("call snake_case_name and a_b_c"))]);
    expect(parseMarkdown("Alba_ and _Dale")).toEqual([p(text("Alba_ and _Dale"))]);
    expect(parseMarkdown("2 * 3 * 4 ** 5")).toEqual([p(text("2 * 3 * 4 ** 5"))]);
    expect(parseMarkdown("**Alba")).toEqual([p(text("**Alba"))]);
  });

  it("parses links", () => {
    expect(parseMarkdown("[Alba](https://example.test/a)")).toEqual([
      p(link("https://example.test/a", text("Alba"))),
    ]);
    expect(parseMarkdown('[Alba](https://example.test/a "Title") ok')).toEqual([
      p(link("https://example.test/a", text("Alba")), text(" ok")),
    ]);
    expect(parseMarkdown("[**Alba**](/people/alba)")).toEqual([p(link("/people/alba", strong(text("Alba"))))]);
    expect(parseMarkdown("[x](https://example.test/a_(b))")).toEqual([
      p(link("https://example.test/a_(b)", text("x"))),
    ]);
    expect(parseMarkdown("[](https://example.test/a)")).toEqual([
      p(link("https://example.test/a", text("https://example.test/a"))),
    ]);
    expect(parseMarkdown("[Alba] (https://example.test/a")).toEqual([
      p(text("[Alba] ("), link("https://example.test/a", text("https://example.test/a"))),
    ]);
  });

  it("autolinks bare http and https URLs without trailing punctuation", () => {
    expect(parseMarkdown("see https://example.test/a?b=1, then http://example.test.")).toEqual([
      p(
        text("see "),
        link("https://example.test/a?b=1", text("https://example.test/a?b=1")),
        text(", then "),
        link("http://example.test", text("http://example.test")),
        text("."),
      ),
    ]);
    expect(parseMarkdown("(https://example.test/a)")).toEqual([
      p(text("("), link("https://example.test/a", text("https://example.test/a")), text(")")),
    ]);
    for (const tail of [".", ",", ";", ":", "!", "?", ")", "?!)."]) {
      expect(parseMarkdown(`https://example.test/a${tail}`)).toEqual([
        p(link("https://example.test/a", text("https://example.test/a")), text(tail)),
      ]);
    }
    expect(parseMarkdown("https://example.test/a_b_c")).toEqual([
      p(link("https://example.test/a_b_c", text("https://example.test/a_b_c"))),
    ]);
    expect(parseMarkdown("<https://example.test/x>")).toEqual([
      p(link("https://example.test/x", text("https://example.test/x"))),
    ]);
    expect(parseMarkdown("xhttps://example.test and https:// and ftp://example.test")).toEqual([
      p(text("xhttps://example.test and https:// and ftp://example.test")),
    ]);
  });

  it("turns images into links and never emits an image node", () => {
    expect(parseMarkdown("![Iris photo](https://example.test/i.png)")).toEqual([
      p(link("https://example.test/i.png", text("Iris photo"))),
    ]);
    expect(parseMarkdown("![](https://example.test/i.png)")).toEqual([
      p(link("https://example.test/i.png", text("https://example.test/i.png"))),
    ]);
    expect(parseMarkdown("![Iris](javascript:alert(1))")).toEqual([p(text("Iris"))]);
    expect(parseMarkdown("![](javascript:alert(1))")).toEqual([]);
  });

  it("parses mentions only at a boundary", () => {
    expect(parseMarkdown("@Alba hi (@Dale) and\n@Iris")).toEqual([
      p(mention("Alba"), text(" hi ("), mention("Dale"), text(") and"), br, mention("Iris")),
    ]);
    expect(parseMarkdown("ping @Alba-Dale_2.")).toEqual([p(text("ping "), mention("Alba-Dale_2"), text("."))]);
    expect(parseMarkdown(`@${"a".repeat(32)}`)).toEqual([p(mention("a".repeat(32)))]);
  });

  it("does not treat emails or malformed names as mentions", () => {
    for (const source of [
      "mail iris@example.test now",
      "a@b.c",
      "x@Alba",
      "@9lives",
      "@ Alba",
      `@${"a".repeat(33)}`,
      "\\@Dale",
    ]) {
      expect(parseMarkdown(source)).toEqual([p(text(source.replace("\\", "")))]);
    }
  });

  it("honours backslash escapes for Markdown punctuation", () => {
    expect(parseMarkdown("\\*Alba\\* \\[x\\](y) \\`z\\` \\\\ \\_Dale\\_ \\# \\<b\\>")).toEqual([
      p(text("*Alba* [x](y) `z` \\ _Dale_ # <b>")),
    ]);
    expect(parseMarkdown("a\\b")).toEqual([p(text("a\\b"))]);
    expect(parseMarkdown("\\# Alba")).toEqual([p(text("# Alba"))]);
  });

  it("merges adjacent text and drops empty inlines and blocks", () => {
    expect(parseMarkdown("Al\\*ba<b></b> Dale")).toEqual([p(text("Al*ba Dale"))]);
    expect(parseMarkdown("<b></b>")).toEqual([]);
    expect(parseMarkdown("*<b></b>*")).toEqual([]);
    expect(parseMarkdown("> <i></i>\n\n- <b></b>\n\n# <u></u>")).toEqual([]);
  });

  it("bounds emphasis nesting depth", () => {
    const blocks = parseMarkdown(`${"*a ".repeat(5000)}${"a* ".repeat(5000)}`);
    expect(blocks.length).toBe(1);
    const first = blocks[0];
    expect(first?.t === "p" ? inlineDepth(first.kids) : -1).toBeLessThanOrEqual(8);
    expect(plainText(blocks).startsWith("a a a")).toBe(true);
  });
});

describe("parseMarkdown link safety", () => {
  const rejected = [
    "javascript:alert(1)",
    "JaVaScRiPt:alert(1)",
    "JAVASCRIPT:alert(1)",
    "\u0001javascript:alert(1)",
    "\u00a0javascript:alert(1)",
    "java\u0000script:alert(1)",
    "javascript&colon;alert(1)",
    "data:text/html;base64,AAAA",
    "DATA:text/html,x",
    "vbscript:msgbox(1)",
    "file:///etc/passwd",
    "ftp://example.test/x",
    "//example.test/x",
    "/\u0001/example.test/x",
    "/\\example.test/x",
    "\\\\example.test/x",
    "https:example.test",
    "http:/example.test",
    "https://",
    "mailto:",
    "example.test/x",
    "#top",
    "/",
  ];

  for (const href of rejected) {
    it(`rejects ${JSON.stringify(href)}`, () => {
      expect(parseMarkdown(`[Dale](${href})`)).toEqual([p(text("Dale"))]);
      expect(parseMarkdown(`say [**Dale**]( ${href} ) now`)).toEqual([
        p(text("say "), strong(text("Dale")), text(" now")),
      ]);
    });
  }

  it("never emits a link for whitespace-split or bare script URLs", () => {
    for (const source of [
      "[Dale](java\nscript:alert(1))",
      "[Dale](java\tscript:alert(1))",
      "[Dale](java script:alert(1))",
      "javascript:alert(1)",
      "<javascript:alert(1)>",
      "[Dale]: javascript:alert(1)",
    ]) {
      expect(JSON.stringify(parseMarkdown(source)).includes('"link"')).toBe(false);
    }
  });

  it("keeps and normalizes allowed hrefs", () => {
    const accepted: ReadonlyArray<readonly [string, string]> = [
      ["https://example.test/a", "https://example.test/a"],
      ["HTTPS://example.test/A", "https://example.test/A"],
      ["http://example.test", "http://example.test"],
      ["Http://example.test/x", "http://example.test/x"],
      ["\u0001https://example.test/a", "https://example.test/a"],
      ["mailto:iris@example.test", "mailto:iris@example.test"],
      ["MAILTO:iris@example.test", "mailto:iris@example.test"],
      ["/inbox/7?x=1#y", "/inbox/7?x=1#y"],
      ["<https://example.test/a>", "https://example.test/a"],
    ];
    for (const [raw, href] of accepted) {
      expect(parseMarkdown(`[Dale](${raw})`)).toEqual([p(link(href, text("Dale")))]);
    }
  });

  it("never nests links or mentions inside a link", () => {
    expect(parseMarkdown("[see https://example.test/a now](/inbox)")).toEqual([
      p(link("/inbox", text("see https://example.test/a now"))),
    ]);
    expect(parseMarkdown("[hi @Alba](/people/alba)")).toEqual([p(link("/people/alba", text("hi @Alba")))]);
    expect(parseMarkdown("[a [b](/b) c](/c)")).toEqual([p(text("[a "), link("/b", text("b")), text(" c](/c)"))]);
    expect(parseMarkdown("[![Iris](/i.png)](/iris)")).toEqual([
      p(text("["), link("/i.png", text("Iris")), text("](/iris)")),
    ]);
  });
});

describe("parseMarkdown raw HTML", () => {
  it("strips tags and keeps their text", () => {
    expect(parseMarkdown('<b>Alba</b> says <i class="x">hi</i><br/>')).toEqual([p(text("Alba says hi"))]);
    expect(parseMarkdown('<a href="javascript:alert(1)">Dale</a>')).toEqual([p(text("Dale"))]);
    expect(parseMarkdown("<img src=x onerror=alert(1)>")).toEqual([]);
    expect(parseMarkdown("<div\nclass=x>Iris</div>")).toEqual([p(text("Iris"))]);
  });

  it("removes script elements with their content", () => {
    expect(parseMarkdown("Dale<script>alert(1)</script> waves")).toEqual([p(text("Dale waves"))]);
    expect(parseMarkdown("<SCRIPT SRC=//example.test/x.js></SCRIPT >Iris")).toEqual([p(text("Iris"))]);
    expect(parseMarkdown("<script>\nalert(1)\n</script>")).toEqual([]);
    expect(parseMarkdown("<script>`</script>Alba`")).toEqual([p(text("Alba`"))]);
  });

  it("drops an unclosed script to the end of its block only", () => {
    expect(parseMarkdown("Alba <script>alert(1)\nstill hidden\n\nIris")).toEqual([p(text("Alba")), p(text("Iris"))]);
    expect(parseMarkdown("Alba <script src=x")).toEqual([p(text("Alba"))]);
    expect(parseMarkdown("- Alba <ScRiPt>x\n- Dale")).toEqual([list(false, [text("Alba")], [text("Dale")])]);
  });

  it("removes iframe elements with their content", () => {
    expect(parseMarkdown('<iframe src="https://example.test/"></iframe>')).toEqual([]);
    expect(parseMarkdown('Alba<IFRAME src="https://example.test/">inner</IFRAME>Dale')).toEqual([
      p(text("AlbaDale")),
    ]);
    expect(parseMarkdown("Alba <iframe src=//example.test>")).toEqual([p(text("Alba"))]);
  });

  for (const name of ["script", "style", "iframe", "object", "embed", "template", "noscript", "svg", "math"]) {
    it(`removes ${name} with its content, closed or unclosed`, () => {
      expect(parseMarkdown(`x<${name}>hidden **Alba**</${name}>y`)).toEqual([p(text("xy"))]);
      expect(parseMarkdown(`x<${name.toUpperCase()} a="b">hidden</${name}>y`)).toEqual([p(text("xy"))]);
      expect(parseMarkdown(`x<${name} a="b">hidden`)).toEqual([p(text("x"))]);
    });
  }

  it("does not treat longer tag names as dangerous elements", () => {
    expect(parseMarkdown("<scripts>Alba</scripts>")).toEqual([p(text("Alba"))]);
    expect(parseMarkdown("<svg-icon>Dale</svg-icon>")).toEqual([p(text("Dale"))]);
  });

  it("strips comments and doctype declarations", () => {
    expect(parseMarkdown("<!-- hidden -->Alba<!doctype html>")).toEqual([p(text("Alba"))]);
    expect(parseMarkdown("Alba<!---->Dale<!-->Iris")).toEqual([p(text("AlbaDaleIris"))]);
    expect(parseMarkdown("Alba <!-- rest of block")).toEqual([p(text("Alba"))]);
    expect(parseMarkdown("<!DOCTYPE html>\nDale")).toEqual([p(text("Dale"))]);
  });

  it("keeps comparison and arrow text unchanged", () => {
    for (const source of [
      "a < b",
      "2 > 1",
      "I <3 Iris",
      "<3",
      "a < b and c > d",
      "x <= y",
      "1 << 2 >> 3",
      "</3",
      "<>",
      "a <b c",
      "x -> y <- z",
      "<alba@example.test>",
    ]) {
      expect(parseMarkdown(source)).toEqual([p(text(source))]);
    }
  });

  it("keeps HTML literal inside code spans", () => {
    expect(parseMarkdown("`<script>alert(1)</script>` and `<!-- x -->`")).toEqual([
      p(code("<script>alert(1)</script>"), text(" and "), code("<!-- x -->")),
    ]);
  });
});

describe("hasOpenFence", () => {
  it("is true while a fence is open", () => {
    for (const source of [
      "```",
      "```js\nconst a = 1;",
      "Alba\n~~~\nx",
      "```\na\n```\n```",
      "```\n~~~",
      "````\n```",
      "```js\r\ncode\r\n",
      "   ```\ncode",
      "~~~\n```\n```",
    ]) {
      expect(hasOpenFence(source)).toBe(true);
    }
  });

  it("is false when no fence is open", () => {
    for (const source of [
      "",
      "Alba",
      "```\na\n```",
      "```js\r\ncode\r\n```\r\n",
      "`inline`",
      "a ``` b",
      "    ```",
      "```a`b```",
      "~~~\n```\n~~~",
      "```\na\n````\nDale",
    ]) {
      expect(hasOpenFence(source)).toBe(false);
    }
  });
});

describe("plainText", () => {
  it("returns the visible text of every block", () => {
    const source = [
      "# Alba",
      "",
      "Hi **Dale** and @Iris, see [docs](https://example.test/d)",
      "next `x` _y_",
      "",
      "- one",
      "- two",
      "",
      "> quoted",
      "> > deeper",
      "",
      "---",
      "",
      "```js",
      "let a;",
      "```",
      "",
      "```mermaid",
      "graph TD",
      "```",
    ].join("\n");
    expect(plainText(parseMarkdown(source))).toBe(
      "Alba\nHi Dale and @Iris, see docs\nnext x y\none\ntwo\nquoted\ndeeper\nlet a;\ngraph TD",
    );
  });

  it("returns an empty string for no blocks", () => {
    expect(plainText([])).toBe("");
    expect(plainText(parseMarkdown("<script>alert(1)</script>"))).toBe("");
  });
});

describe("adversarial input", () => {
  const cases: ReadonlyArray<readonly [string, string]> = [
    ["50000 stars", "*".repeat(50000)],
    ["50000 stars inside a word", `a${"*".repeat(50000)}b`],
    ["star pairs around words", `a${"*".repeat(25000)}b${"*".repeat(25000)}c`],
    ["alternating star openers", "*a".repeat(25000)],
    ["mixed unmatched markers", "*a _b ".repeat(10000)],
    ["underscore closers without openers", `${"*a ".repeat(10000)}${"a_ ".repeat(10000)}`],
    ["50000 open brackets", "[".repeat(50000)],
    ["50000 close brackets", "]".repeat(50000)],
    ["nested bracket pairs", `${"[".repeat(25000)}${"]".repeat(25000)}`],
    ["unterminated link tails", "[a](".repeat(12500)],
    ["unterminated link tails with a final paren", `${"[a](x ".repeat(10000)})`],
    ["unterminated link titles", "[a](x '".repeat(8000)],
    ["image openers", "![".repeat(25000)],
    ["20000 backticks", "`".repeat(20000)],
    ["20000 backticks inside a line", `a ${"`".repeat(20000)} b`],
    ["20000 backtick pairs", "a`".repeat(20000)],
    ["escaped backticks before runs", "\\``a ".repeat(8000)],
    ["backtick runs of distinct lengths", Array.from({ length: 200 }, (_, k) => `${"`".repeat(k + 1)}a`).join(" ")],
    ["tag openers without a close", "<a ".repeat(20000)],
    ["script openers", "<script".repeat(10000)],
    ["comment openers", "<!--".repeat(12500)],
    ["angle brackets", "<".repeat(50000)],
    ["quote markers on one line", ">".repeat(50000)],
    ["spaced quote markers", `${"> ".repeat(25000)}x`],
    ["quote lines", ">\n".repeat(25000)],
    ["list markers", "- ".repeat(25000)],
    ["list lines", "- a\n".repeat(12500)],
    ["hashes", "#".repeat(50000)],
    ["leading spaces", `${" ".repeat(50000)}x`],
    ["heading with trailing spaces", `# a${" ".repeat(50000)}x`],
    ["backslashes", "\\".repeat(50000)],
    ["at signs", "@".repeat(50000)],
    ["url schemes", "https://".repeat(6000)],
    ["url punctuation", `https://${".".repeat(50000)}`],
    ["blank lines", "\n".repeat(50000)],
    ["parentheses in a link tail", `[a](${"(".repeat(50000)}`],
  ];

  for (const [name, source] of cases) {
    it(`parses ${name} quickly`, () => {
      parseMarkdown("warm *up* `x` [a](/b) <b>c</b>");
      let blocks: ReadonlyArray<Block> = [];
      const spent = elapsed(() => {
        blocks = parseMarkdown(source);
        hasOpenFence(source);
      });
      expect(spent).toBeLessThan(200);
      expect(Array.isArray(blocks)).toBe(true);
      expect(typeof plainText(blocks)).toBe("string");
    });
  }

  it("never throws on malformed input", () => {
    for (const source of [
      "\u0000\u0001\u0002",
      "\ud800 *a* \udc00",
      "[](",
      "[]()",
      "![](",
      "]()",
      "*_*_*_",
      "`",
      "<",
      "</",
      "<!",
      "<!-",
      "\\",
      "@",
      "> ",
      "- ",
      "1. ",
      "```",
      "~~~~",
      "[a](<b)",
      '[a](b "c)',
      "[a](b 'c' d)",
    ]) {
      expect(() => plainText(parseMarkdown(source))).not.toThrow();
      expect(() => hasOpenFence(source)).not.toThrow();
    }
  });
});
