import { join } from "node:path";
import { parseArgs } from "node:util";

import { createWorld } from "@quarterdeck/client-runtime";

import { createStandin } from "./server.ts";

const { values } = parseArgs({
  options: {
    port: { type: "string", default: "5810" },
    dist: { type: "string", default: "" },
    mode: { type: "string", default: "local" },
    seed: { type: "string", default: "example" },
  },
});

const app = join(import.meta.dirname, "..", "..");
const server = createStandin({
  makeWorld: () =>
    createWorld({
      mode: values.mode === "hosted" ? "hosted" : "local",
      seed: values.seed === "bench" ? "bench" : "example",
      now: () => Date.now(),
      later: (run, ms) => {
        setTimeout(run, ms);
      },
      theme: "system",
    }),
  dist: values.dist === "" ? null : values.dist,
  mediaDir: join(app, "web", "public", "example"),
});

server.listen(Number(values.port), "127.0.0.1", () => {
  console.log(`quarterdeck stand-in on http://127.0.0.1:${values.port}`);
});
