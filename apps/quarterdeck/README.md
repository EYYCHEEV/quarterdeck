# Quarterdeck app

The Quarterdeck web app: Dockets (decisions that wait on you), Projects (every ask and its stage), Chats (one thread per seat) and Settings. It speaks the `home-api/2` routes that `qd-local` and the hosted home serve.

## What is where

| Folder | What it holds |
| --- | --- |
| `packages/contracts` | The app's own types, and the readers that turn `home-api/2` replies into them. |
| `packages/client-runtime` | Everything that needs no browser: the HTTP client and event stream, queue order, receipts, selection, quotes, follow-the-end, shortcuts, the two-tap answer deck, Markdown and diagrams, and the example world. |
| `standin` | A small Node server that answers the same routes from the example world. For development, tests and the UI benchmark. Never deploy it. |
| `web` | The React app. `src/shell` is the frame, `src/screens` the four screens, `src/state/app.ts` the one store. |
| `tools` | Build checks and the benchmark fixture hooks. |

## Run it

Use Node 22.21.0. From this folder:

```sh
npm ci --ignore-scripts
npm run build:a
npm run standin -- --dist dist-a --port 5810
```

Open `http://127.0.0.1:5810/`. The stand-in takes `--mode local|hosted` and `--seed example|bench`.

Served as static files with no home server behind them, the app shows the same example data and says so in the rail.

Against a real `qd-local`, open the link it prints. The link ends in `#bootstrap=` and a one-time word. The app trades that word for a session cookie once and removes it from the address bar.

## Checks

```sh
npm run typecheck
npm run lint
npm run test:unit
QD_CHROME=/path/to/chrome-headless-shell npm run test:browser
npm run build:a && npm run build:b && npm run check:builds && npm run check:bundle
```

The browser tests run in the pinned Chrome for Testing headless shell (see `docs/operations/CI.md`). Set `QD_CHROME` to its path. Never run `npx playwright install`.

Those checks use the stand-in. One more runs the built app against the two real servers, `qd-local` and `qd-web`, first over HTTP and then in the pinned browser with `tools/real-smoke.mjs` (quote a message, attach a picture, send, open an HTML proof, change the theme). From the repository root:

```sh
(cd apps/quarterdeck && npm run build)
QD_CHROME=/path/to/chrome-headless-shell QD_APP_DIST=apps/quarterdeck/dist python3 -B -m unittest apps/server/qd-web/tests/test_home_pair.py
```

## UI benchmark

The frozen benchmark drives a running app. Serve the build with the benchmark seed and point the runner's fixture hook at `tools/bench-fixture.mjs`:

```sh
npm run standin -- --dist dist-a --port 5811 --seed bench
QD_BENCH_FIXTURE=apps/quarterdeck/tools/bench-fixture.mjs node bench_runner.mjs --app quarterdeck --url http://127.0.0.1:5811
```

The hooks reset the stand-in before each flow, make a seat speak, and take a machine offline. They call `POST /standin/reset`, `/standin/say` and `/standin/machine`, which only the stand-in has.

## Choices worth knowing

- A one-way decision takes two taps on Send: the first shows the exact effect, the second within five seconds sends it. Picking an option never sends.
- When a card's machine is not current, every decision control is disabled and the card says why and since when. Nothing is queued for later.
- The event stream runs in a shared worker where the browser has one, so many tabs hold one connection, and a theme change is saved from there so that leaving the page cannot cut it off. Without a shared worker, each tab holds its own stream.
- Filters on Dockets are buttons, not `<select>` menus: WebKit reports a content-policy error for every `<select>` under the server's strict policy.
- The theme lives in Settings, Appearance. It is kept on the device for the first paint and on the server for other devices.
- An HTML proof file is shown only when asked for, in a frame with scripts off.
- A picture is uploaded when it is picked, and its thumbnail in the composer is the copy the server kept, already without its metadata. The page policy therefore needs no `blob:` source. A send may carry up to eight pictures, with or without text or a quote. The example world has no server, so it refuses a picture.

## Keys

Mod is Ctrl or Cmd. `Mod+K` search, `Mod+F` find in chat, `Mod+B` rail, `Mod+,` Settings, `Mod+/` all shortcuts. In a chat, not typing: `J` `K` move, `Shift+J` `Shift+K` extend, `X` select, `R` reply, `F` forward, `C` copy, `I` write. `Esc` closes one layer at a time.
