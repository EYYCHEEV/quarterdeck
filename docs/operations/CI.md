# CI

Every pull request and every push to `main` runs `.github/workflows/ci.yml` on GitHub-hosted runners: `ubuntu-24.04`, and `macos-15` for the one job that runs the bot tools on a Mac. No job in this repository runs on a self-hosted runner.

This page lists the lanes, the required checks, the pin rules, and the rules that keep secrets out of reach.

The stdlib-only `tools/ci/workflow-contexts` checker runs through the CI tool tests on every pull request. It checks expressions against GitHub's documented [context availability table](https://docs.github.com/en/actions/reference/workflows-and-actions/contexts#context-availability), checks the placement of status functions and `hashFiles()`, and rejects unknown workflow, job and step keys or flow-style mappings it cannot place. It supports this repository's block-style YAML; it is not GitHub's own parser.

## Lanes

| Lane | What it runs | Pinned by | Timeout |
|---|---|---|---|
| python | The bot-tool unittest suites: `signup`, `mail`, `golive/connect` and `qd-client-wheel` | The runner's `python3` | 10 min |
| server | Each server suite in its own process with an allowlisted environment, through `deploy/server_lane.py`. The lane first builds each package layout and stops if one holds the public `signup_flow.py` or `qd_jmap.py`, a link, a linked folder, an archive or a special file, or if a package manifest lists a public copy. Four chat tests of Backchannel (the owner's older chat and approvals app, in `apps/server/captain-app`) need Node, and the lane stops with one plain line if it is missing. The job's only permission is `contents: read`, and it has no secrets | A job container pinned by digest to `docker.io/library/python@sha256:0aecac02dc3d4c5dbb024b753af084cafe41f5416e02193f1ce345d671ec966e`, the image the `approval-qd` service uses in `deploy/approval-qd/compose.approval-qd.json`, and Node 22.21.0 by checksum in `tools/ci/pins.json` | 20 min |
| extension | `bun test` for `omp-quarterdeck` | `oven-sh/setup-bun` by commit, Bun 1.3.14 | 10 min |
| extension-macos | The bot tools on a Mac: the `mail`, `golive/connect` and `qd-client-wheel` unittest suites, `bun test` for `omp-quarterdeck`, and the install guide checksum tests with `shasum` required. The tests run the examples from `omp-quarterdeck/INSTALL.md` and check that only a matching archive with one checksum is unpacked. The job has no secrets and its only permission is `contents: read` | `oven-sh/setup-bun` by commit, Bun 1.3.14; the runner's `python3` | 15 min |
| web-static | In `apps/web`: `npm ci --ignore-scripts`, `npm audit signatures`, lint, typecheck, `test:data` and `test:taskcard` | Node 22.21.0 linux-x64 by checksum in `tools/ci/pins.json`, and the lock file's integrity values | 10 min |
| web-build | Builds `npm run build:app -- --server` and `npm run build:app -- --server --chat`, and writes each bundle's sha256 to the job summary. It publishes no release artifact | As web-static | 10 min |
| web-browser | `test:app` and `test:chat` | Playwright 1.64.1 from the lock file, and the Chrome for Testing headless shell below | 25 min |
| web-design | `design:check` as four parallel jobs, one per size: 390, 744x1133, 1133x744 and 1512. The 390 job also measures the first screen | As web-browser | 40 min each |
| web-design-selftest | The design check at 390 with a planted spill. It must exit with code 1 and print a failure line, or the lane fails | As web-browser | 30 min |
| leaks | gitleaks 8.30.1: `dir` on the checkout and `git` on the pull request's own commits. It loads `tools/ci/gitleaks.toml`: the default rules plus three per-file exceptions for the named digest fields listed there, for `generic-api-key` only. Other keys, files and rules still fail, as do values in the five named fields that are not exactly 64 lowercase hex characters. A different 64-character hex value, or a repeated matching line for one of those five fields, passes this public scan. The maintainers' own scan before each push checks those fields with the default rules, without this file. Inline allow markers are not honored. gitleaks always reads a `.gitleaksignore` file at the top of the checkout, whatever its options say, so this repository keeps none, and the scan step fails right before it runs gitleaks if one is there. A pull request that changes `tools/ci/` or `.github/` can change what this job runs, so those changes are reviewed as code. Output is redacted: the rule id and the path only | The tarball and its checksums file, by sha256 in `tools/ci/pins.json` | 10 min |
| no-comments | Python by its tokenizer; `.ts`, `.tsx`, `.js`, `.jsx`, `.mjs`, `.cjs`, `.mts` and `.cts` by a scanner that skips strings, template literals, regular expressions and JSX text and reports every `//` and `/* */` outside them, also after code on the same line; `.css`, `.html`, `.yml` and shell files by their own checks. The keep-list is empty. Inside `apps/web`, the web-static lane also runs the syntax-aware TypeScript scanner through `npm run lint`. The lane checks file kinds too: no symlinks or special files, and every binary file listed by sha256 in `tools/ci/binaries.txt` | Scripts in this repository | 5 min |
| repo-static | `tools/ci/check_static.py` with every check on: no comments, lint, format, types, dead code, secrets and the contract checksums. Then the `packages/qd-cli` unittest suite with `QD_REQUIRE_STATIC_TOOLS` set to `1`, and its Hypothesis property tests through `uvx` with `QD_REQUIRE_HYPOTHESIS` set to `1`, so a test fails where it would skip for a missing tool. These three steps load the pinned OpenSSL through `LD_LIBRARY_PATH`, because the command signature checks need OpenSSL 3.5 or newer and the runner's own is older. The job has no secrets and its only permission is `contents: read` | uv 0.8.15 x86_64-unknown-linux-gnu, gitleaks 8.30.1 and OpenSSL 3.5.10 linux-64 by checksum in `tools/ci/pins.json`; Hypothesis 6.170.36 by exact version in the workflow; the runner's `python3` | 15 min |
| pr-title | The title is a conventional commit title | None | 2 min |
| release-build | Both jobs of `.github/workflows/release-build.yml`, the file a release calls, on the pull request's merge result or on the pushed commit, with the version from `omp-quarterdeck/package.json`. Every step runs except the check that the commit is already on `main`. The build job writes the sums of the four parts to its job summary. Its only permission is `contents: read`. It gets no configured secret and no exported `GH_TOKEN`; GitHub's automatic `GITHUB_TOKEN` is still there, read-only | As web-static for the web bundle; the runner's `python3` for the rest | 15 min and 20 min |
| qd-check | The aggregate. It always runs. It fails if any lane failed or was skipped when it should not have been | None | 2 min |

Path filters only choose which lanes do real work. `qd-check` always runs, so a required check is never left unreported.

On a pull request the `changes` job runs `tools/ci/ci-changes`. It reads the files the pull request would change on `main` and counts a filtered lane as needed only when one of them is in a place that lane's app reads:

- The five web lanes (`web-static`, `web-build`, `web-browser`, `web-design` and `web-design-selftest`) run for a change in `apps/web`, or in `licenses`, `deploy/qd-web` or `deploy/captain-app`, which the font test in `apps/web` reads.
- The three new app lanes (`app-static`, `app-build` and `app-browser`) run for a change in `apps/quarterdeck`, or in `apps/server`, which the new app's bundle check loads. After its browser tests, `app-browser` builds the app and runs `apps/server/qd-web/tests/test_home_pair.py` with `QD_APP_DIST` set: the built app, served by a real `qd-local` and a real `qd-web`, over HTTP and in the pinned browser. That one step loads the pinned OpenSSL 3.5.10 through `LD_LIBRARY_PATH`, because the hosted home signs its commands; the `npm` steps keep the runner's own OpenSSL.
- All eight run for a change in `.github` or `tools/ci`, to a lock file in any folder, or to any file at the top of the repository. A lock file is a file named `package-lock.json`, `npm-shrinkwrap.json`, `pnpm-lock.yaml` or `pylock.toml`, a name that starts with `pylock.` and ends with `.toml`, or any name that ends with `.lock` or `.lockb`.
- All eight run on every push to `main`, and whenever the changed files cannot be read.
- An app with no `package.json` keeps its lanes off.
- A change in `packages/qd-cli`, `formal` or `.githooks` turns on none of the eight. The map names these three folders, so this is a choice and not an accident: only `repo-static` reads them, and it is not filtered. `repo-static` also reads `apps/server/api/contracts-v1`, `pyproject.toml` and `tools/ci`, which the rules above already cover.

The `changes` job sets `CI_CHANGES_MODE` to `enforce`, so a lane that is not needed is skipped, and `qd-check` requires it to be skipped. Only that exact value turns skipping on. Any other value, or none, is observe mode: every filtered lane of an app that has its `package.json` still runs, as it did before the map, and the `changes` job only names the lanes the map would have skipped, by job name, in its log and in its job summary. Observe mode ran first, and two pull requests showed only right skips. To go back to observe mode, remove the `CI_CHANGES_MODE` line from the `changes` job.

The other lanes (`python`, `server`, `extension`, `extension-macos`, `no-comments`, `leaks`, `repo-static`, `pr-title` and `release-build`) are not filtered. `repo-static` runs on every change because its checks are the ones the commit hook runs, and a contributor can skip a hook. `qd-check` requires each filtered lane to have succeeded when it was turned on and to have been skipped when it was not.

## Commit hook

`tools/ci/install-hooks.sh` sets `core.hooksPath` to `.githooks` in the clone that holds it and prints the value. Running it again changes nothing. From then on each commit runs `.githooks/pre-commit`. The hook exports the staged index to a temp folder, runs that copy's `tools/ci/check_static.py` with the same flags as the `repo-static` lane, and removes the folder on exit. It judges what the commit would contain: an unstaged change or an untracked file plays no part. The hook needs `python3`, `uv` and `gitleaks` on the path.

## Required checks

A pull request needs three checks green on its current head before it can be merged.

- `qd-check`: the aggregate of every lane.
- `qd-review`: posted by a maintainer once the review of the current head is done. For a sensitive path, the review includes a security review.
- `pr-title`: the conventional title.

The merge rules are in [LIFECYCLE.md](LIFECYCLE.md).

## Pinned actions

The repository allows exactly four actions, each pinned by full commit SHA:

| Action | Commit |
|---|---|
| `actions/checkout` | `3d3c42e5aac5ba805825da76410c181273ba90b1` |
| `oven-sh/setup-bun` | `0c5077e51419868618aeaa5fe8019c62421857d6` |
| `actions/upload-artifact` | `cf430e030ddbb5b0abf93d22962f4752f3646cd9` |
| `actions/download-artifact` | `9000827ccba6bdab643e8b6fd33ac0654aef8333` |

A workflow never refers to an action by tag or branch. Node, the browser, gitleaks, uv and OpenSSL come from `tools/ci/pins.json` through `tools/ci/fetch-pinned`, so they need no extra action. `fetch-pinned` checks uv the way it checks the browser: the size and sha256 of the download, the sha256 of the unpacked `uv` binary, and the version it prints, `uv 0.8.15`. OpenSSL is the conda-forge package `openssl-3.5.10-h781a0a9_0.conda`: `fetch-pinned` checks the size and sha256 of the download and the sha256 of the unpacked `lib/libcrypto.so.3`, and unpacks the package with Python's own zstd from Python 3.14, or with the `zstd` program before that. A step uses it only when its `LD_LIBRARY_PATH` names the unpacked `openssl/lib` folder. The `server` job runs in a container image pinned by digest in `.github/workflows/ci.yml`, the same image that the `approval-qd` service uses.

The `ubuntu-24.04` and `macos-15` runner images are updated by GitHub and cannot be pinned by digest. Every tool that matters is pinned inside them, except the `python3` of the `macos-15` image.

## The browser

- Playwright is pinned to 1.64.1, exactly, in `apps/web/package.json` and in the lock file.
- The browser is the Chrome for Testing headless shell 156.0.8078.80, fetched by `tools/ci/fetch-pinned chrome-headless-shell` from the official Chrome for Testing storage.
- `fetch-pinned` checks four things and fails the job if any one differs: the size of the download, the sha256 of the zip file, the sha256 of the unpacked binary, and the version the binary prints, `Google Chrome for Testing 156.0.8078.80`. The expected values are in `tools/ci/pins.json`.
- The tests start the browser from the path in the `QD_CHROME` environment variable. If it is not set, the run fails. It never falls back to another browser.
- Never run `npx playwright install`. It downloads an unpinned build.

Before first-screen loads, `design:check` calibrates the same browser in a fresh unthrottled page: seven runs of a fixed workload (30 million integer-compute iterations, then 256 grid elements and 256 forced-layout reads), taking their median. The CPU rate is `4 × REFERENCE_MS / host median`, shared by both builds; rates below 1 or above 16 fail, and the 2,000 ms line stays fixed (a miss is carded only when `origin/main` has no `apps/web`). To retake `REFERENCE_MS`, use a quiet reference host and the CI-pinned chrome-headless-shell, launch five separate seven-sample runs, and take the median of those five medians. The 142.20 ms reference was measured on 2026-11-08 with version 156.0.8078.80.

## Add a lane

1. Add the job to `.github/workflows/ci.yml` with its own `timeout-minutes` and `permissions: contents: read`, or less.
2. Use only the four pinned actions. Get any tool you need through `tools/ci/pins.json` and `tools/ci/fetch-pinned`.
3. Do not put a path filter on the lane in a way that could leave a required check unreported.
4. Add the lane to the `needs` list of `qd-check`, and to the result test in that job.
5. Add the lane to the table on this page.
6. Follow the secret rules below.

## Move a pin

A pin is an action commit, a tool version in `tools/ci/pins.json`, the browser, the container image digest of the `server` job, or a lock file entry.

1. Make one pull request that moves only that pin and its record.
2. Name the old value, the new value and the reason in the pull request.
3. The pull request gets a security review.
4. Where a pin record requires it, the maintainer approves the move before it is merged.

A new action needs the same pull request and also a change of the repository's allowed-actions list, which a maintainer makes. Moving Node to a new major version is its own pull request. Setup never selects a later patch version by itself.

## Keep secrets out

No configured secret is reachable from a pull request. Every job still gets GitHub's automatic `GITHUB_TOKEN`, with only the grants in its own block, so a pull request's jobs get a read-only token.

- Every workflow starts with `permissions: {}`. Jobs get only the grants listed in their own block, and none gets write access, except the manual release job described below.
- `actions/checkout` runs with `persist-credentials: false`.
- No workflow uses `pull_request_target`, and no `workflow_run` runs code from a pull request.
- No job uses a self-hosted runner.
- The repository has no Actions secrets, no environments and no deploy keys. Fork pull requests need a maintainer's approval before their workflows run.
- The only job that can write is the manual bot-tool release `draft` job in `.github/workflows/release.yml`. It has `contents: write` and nothing else, no configured secret and no pull request trigger. See [RELEASES.md](RELEASES.md).
- Superseded pull request runs are cancelled. Runs on `main` never cancel each other.
- GitHub secret scanning and push protection are on.

## Logs and artifacts

- Jobs print the kind of a finding and its path, never the value. Bundle sha256 values are fine.
- Artifacts are kept for 7 days. In the CI workflow's own jobs, only failure pictures made from fixture data are uploaded. A step first refuses any failure file that is not a picture, the upload runs only when that step passed, and it takes only `.png` files. A test in `tools/ci` fails if an upload step loses that guard. The release build file keeps its built files for 7 days between its two jobs, both when a release calls it and when the `release-build` lane calls it.
- Screenshots are never committed. A screenshot that CI makes is a 7-day artifact made from fixture data.
- No file that CI produces is a release input.
