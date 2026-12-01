"""Report files: SARIF (GitHub code scanning / Security tab, most IDEs) and a standalone HTML page."""

from __future__ import annotations

import datetime as _dt
import hashlib
import html
import json

from . import __version__
from .review import SEVERITIES, Finding

INFO_URI = "https://github.com/Lauv24/aireview"
SARIF_LEVEL = {"high": "error", "medium": "warning", "low": "note"}
SECURITY_SEVERITY = {"high": "8.0", "medium": "5.0", "low": "2.0"}  # how GitHub ranks alerts
RULES = {
    "high": ("aireview/high", "High-severity problem",
             "A bug, crash, data-loss risk or security hole found by AI review."),
    "medium": ("aireview/medium", "Medium-severity problem",
               "A likely problem or fragile code found by AI review."),
    "low": ("aireview/low", "Low-severity problem", "A minor issue worth fixing, found by AI review."),
}


def _message(f: Finding) -> str:
    parts = [f.title]
    if f.explanation:
        parts.append(f.explanation)
    if f.suggestion:
        parts.append("Fix: " + f.suggestion)
    return "\n\n".join(parts)


def to_sarif(findings: list[Finding], model: str = "") -> dict:
    rules = [{
        "id": rid,
        "name": name.replace(" ", "").replace("-", ""),
        "shortDescription": {"text": name},
        "fullDescription": {"text": desc},
        "defaultConfiguration": {"level": SARIF_LEVEL[sev]},
        "properties": {"security-severity": SECURITY_SEVERITY[sev], "tags": ["ai-review"]},
    } for sev, (rid, name, desc) in RULES.items()]
    results = []
    for f in findings:
        fingerprint = hashlib.sha256(f"{f.file}|{f.line}|{f.title.lower()}".encode()).hexdigest()[:32]
        results.append({
            "ruleId": RULES[f.severity][0],
            "ruleIndex": list(RULES).index(f.severity),
            "level": SARIF_LEVEL[f.severity],
            "message": {"text": _message(f)},
            "locations": [{"physicalLocation": {
                "artifactLocation": {"uri": f.file.replace("\\", "/"), "uriBaseId": "%SRCROOT%"},
                "region": {"startLine": f.line or 1},
            }}],
            "partialFingerprints": {"aireview/v1": fingerprint},
        })
    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [{
            "tool": {"driver": {
                "name": "aireview",
                "version": __version__,
                "informationUri": INFO_URI,
                "rules": rules,
                "properties": {"model": model} if model else {},
            }},
            "results": results,
        }],
    }


def write_sarif(path: str, findings: list[Finding], model: str = "") -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(to_sarif(findings, model), fh, indent=2)


_CSS = """
:root { --bg:#ffffff; --fg:#1f2328; --muted:#59636e; --card:#f6f8fa; --border:#d1d9e0;
        --high:#cf222e; --medium:#9a6700; --low:#0969da; --code:#eff2f5; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#0d1117; --fg:#e6edf3; --muted:#9198a1; --card:#151b23; --border:#3d444d;
          --high:#ff7b72; --medium:#d29922; --low:#58a6ff; --code:#1f2630; } }
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--fg);
       font: 15px/1.55 -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; }
main { max-width: 960px; margin: 0 auto; padding: 32px 16px 64px; }
h1 { font-size: 24px; margin: 0 0 4px; }
.meta { color: var(--muted); margin-bottom: 20px; }
.summary { display:flex; gap:12px; flex-wrap:wrap; margin-bottom: 28px; }
.pill { border:1px solid var(--border); border-radius: 999px; padding: 4px 14px; background: var(--card); }
.pill b { margin-right: 4px; }
h2 { font-size: 16px; font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
     border-bottom: 1px solid var(--border); padding-bottom: 6px; margin: 28px 0 12px; word-break: break-all; }
.finding { background: var(--card); border:1px solid var(--border); border-left-width: 4px;
           border-radius: 8px; padding: 12px 16px; margin-bottom: 12px; }
.finding.high { border-left-color: var(--high); } .finding.medium { border-left-color: var(--medium); }
.finding.low { border-left-color: var(--low); }
.head { display:flex; gap:10px; align-items: baseline; flex-wrap: wrap; }
.sev { font-weight: 700; font-size: 12px; letter-spacing: .04em; text-transform: uppercase; }
.sev.high { color: var(--high); } .sev.medium { color: var(--medium); } .sev.low { color: var(--low); }
.line { color: var(--muted); font-size: 13px; }
.title { font-weight: 600; }
.finding p { margin: 8px 0 0; }
pre { background: var(--code); border-radius: 6px; padding: 10px 12px; overflow-x: auto; margin: 8px 0 0;
      font: 13px/1.5 ui-monospace, SFMono-Regular, Consolas, monospace; white-space: pre-wrap; }
.empty { font-size: 18px; padding: 40px 0; text-align: center; }
.errors { color: var(--muted); margin-top: 24px; }
"""


def to_html(findings: list[Finding], model: str = "", errors: list[str] | None = None,
            title: str = "aireview report") -> str:
    esc = html.escape
    now = _dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    counts = {s: sum(1 for f in findings if f.severity == s) for s in SEVERITIES}
    pills = "".join(f'<span class="pill"><b class="sev {s}">{counts[s]}</b>{s}</span>' for s in SEVERITIES)
    body: list[str] = []
    if not findings:
        body.append('<p class="empty">No problems found.</p>')
    current = None
    for f in findings:
        if f.file != current:
            current = f.file
            body.append(f"<h2>{esc(f.file)}</h2>")
        parts = [f'<div class="finding {f.severity}"><div class="head">',
                 f'<span class="sev {f.severity}">{f.severity}</span>',
                 f'<span class="line">line {f.line if f.line else "?"}</span>',
                 f'<span class="title">{esc(f.title)}</span></div>']
        if f.explanation:
            parts.append(f"<p>{esc(f.explanation)}</p>")
        if f.suggestion:
            parts.append(f"<p><b>Fix</b></p><pre>{esc(f.suggestion)}</pre>")
        parts.append("</div>")
        body.append("".join(parts))
    if errors:
        body.append('<div class="errors">' + "".join(f"<p>⚠ {esc(e)}</p>" for e in errors) + "</div>")
    meta = f"{len(findings)} finding(s) · {now}" + (f" · model: {esc(model)}" if model else "") + \
           f" · aireview {__version__}"
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{esc(title)}</title><style>{_CSS}</style></head><body><main>"
            f"<h1>{esc(title)}</h1><div class=\"meta\">{meta}</div>"
            f'<div class="summary">{pills}</div>{"".join(body)}</main></body></html>')


def write_html(path: str, findings: list[Finding], model: str = "", errors: list[str] | None = None) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(to_html(findings, model, errors))
