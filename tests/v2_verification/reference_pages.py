import html
import pathlib
import re

PLANTS = frozenset({"header_theme_toggle", "offline_submit_enabled", "unsandboxed_proof"})
NO_PLANTS: frozenset[str] = frozenset()
APP_PATH = re.compile(r"/(?:|queue(?:/[^/]+)?|projects|lanes/[^/]+|chat/[^/]+|settings(?:/[^/]+)?)")
SCRIPT_PATH = "/assets/reference-app.js"
STYLE_PATH = "/assets/reference-app.css"
STYLE = """
html { color-scheme: light dark; }
html[data-look='dark'] { background: #05090d; color: #e8eef4; }
html[data-look='light'] { background: #f7f4ed; color: #1b2733; }
body { margin: 0; font-family: sans-serif; font-size: 15px; }
[hidden] { display: none !important; }
.shell { display: grid; grid-template-columns: 280px 1fr; height: 100vh; }
.shell[data-layout='tablet'] { grid-template-columns: 232px 1fr; }
.shell[data-layout='phone'] { grid-template-columns: 1fr; grid-template-rows: 1fr 56px; }
.rail { display: flex; flex-direction: column; gap: 4px; padding: 8px; border-right: 1px solid #8a8a8a; min-width: 0; }
.tabs { display: grid; grid-auto-flow: column; grid-auto-columns: 1fr; border-top: 1px solid #8a8a8a; }
.rail a, .tabs a, .rail button, .tabs button { min-height: 44px; display: flex; align-items: center; }
.main { display: flex; min-width: 0; min-height: 0; overflow: hidden; }
.col { flex: 1; min-width: 0; display: flex; flex-direction: column; overflow: hidden; }
.col-list { flex: 0 0 400px; border-right: 1px solid #8a8a8a; overflow: auto; }
.shell[data-layout='tablet'] .col-list, .shell[data-layout='phone'] .col-list { flex: 1; }
.scroll { flex: 1; overflow: auto; padding: 12px; }
.deck { border-top: 1px solid #8a8a8a; padding: 12px; display: grid; gap: 8px; }
.options { display: grid; gap: 8px; }
.row, .seat { display: block; min-height: 44px; padding: 8px; }
[data-testid^='docket-option-'], [data-testid='docket-submit'], [data-testid^='theme-option-'] {
  min-height: 44px; min-width: 44px; font: inherit;
}
[data-testid='docket-more-input'], [data-testid='composer-input'] {
  font: inherit; font-size: 15px; width: 100%; box-sizing: border-box; min-height: 88px;
}
.shell[data-layout='phone'] [data-testid='docket-more-input'],
.shell[data-layout='phone'] [data-testid='composer-input'] { font-size: 17px; }
[data-testid='what-changed'] { list-style: none; padding: 0; }
[data-testid='what-changed'] li { border-left: 2px solid #d9d0c1; padding-left: 8px; margin: 4px 0; }
[data-testid='what-changed'] li[data-changed='true'] { border-left-color: #5b3fc4; }
[data-msg-body], [data-testid='quote-ref'] { white-space: pre-wrap; overflow-wrap: anywhere; }
[data-testid='msg-row'] { padding: 8px; }
[data-testid='msg-row'][data-selected='true'] { outline: 2px solid #5b3fc4; }
[data-testid='quote-ref'] { display: block; border: 0; background: none; font: inherit; text-align: left; }
img, iframe { max-width: 100%; }
.layer { position: fixed; inset: 24px; background: #ffffff; color: #1b2733; border: 1px solid #8a8a8a; padding: 12px; }
.layer iframe { width: 100%; height: 80%; }
"""
SCRIPT = (pathlib.Path(__file__).resolve().parent / "reference_app.mjs").read_text(encoding="utf-8")
ASSETS: dict[str, tuple[str, str]] = {
    SCRIPT_PATH: ("text/javascript; charset=utf-8", SCRIPT),
    STYLE_PATH: ("text/css; charset=utf-8", STYLE),
}


def is_app_path(path: str) -> bool:
    return APP_PATH.fullmatch(path) is not None


def shell(plants: frozenset[str] = NO_PLANTS) -> str:
    planted = html.escape(" ".join(sorted(plants)), quote=True)
    return (
        f'<!doctype html><html lang="en" data-look="light" data-plants="{planted}"><head>'
        '<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>Quarterdeck reference</title><link rel="stylesheet" href="{STYLE_PATH}"></head><body>'
        f'<div id="root"></div><div id="layer"></div><script type="module" src="{SCRIPT_PATH}"></script>'
        "</body></html>"
    )
