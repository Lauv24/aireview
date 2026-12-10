"""Report files: SARIF (GitHub code scanning / Security tab, most IDEs) and a standalone HTML page."""

from __future__ import annotations

import datetime as _dt
import hashlib
import html
import json
import os
import re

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


_ASSETS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "report_assets")
_FONTS = ("https://fonts.googleapis.com/css2?family=Manrope:wght@400;500;600;700;800"
          "&family=Fira+Code:wght@400;500&display=swap")
_ROW_RE = re.compile(r"^\s*(\d+) ([+ ]) (.*)$")
_SPECIMENS = 12     # files listed in the examination before the rest are grouped
_AROUND = 3         # lines of code kept around each finding
_STEPS_X = (100, 300, 500, 700, 900)   # beat positions on the 1000-wide trace


def _asset(name: str) -> str:
    with open(os.path.join(_ASSETS, name), encoding="utf-8") as fh:
        return fh.read()


def _code_rows(chunks) -> dict[str, dict[int, tuple[str, bool]]]:
    """New-file lines seen in the diff, per file: {path: {line: (text, added)}}."""
    rows: dict[str, dict[int, tuple[str, bool]]] = {}
    for c in chunks or []:
        seen = rows.setdefault(c.path, {})
        for raw in c.text.splitlines():
            m = _ROW_RE.match(raw)
            if m:
                seen.setdefault(int(m.group(1)), (m.group(3), m.group(2) == "+"))
    return rows


def _excerpt(rows: dict[int, tuple[str, bool]], lines: set[int]) -> list[int | None]:
    """Line numbers to show around the flagged lines; None marks skipped lines."""
    keep = sorted(n for n in rows if any(abs(n - l) <= _AROUND for l in lines))
    out: list[int | None] = []
    for n in keep:
        if out and out[-1] is not None and n != out[-1] + 1:
            out.append(None)
        out.append(n)
    return out


def _inline(text: str) -> str:
    """Escape text and show `backticked` parts as code, the way models write them."""
    return re.sub(r"`([^`\n]+)`", r"<code>\1</code>", html.escape(text))


def _unfence(text: str) -> str:
    """Drop the ``` fence lines models wrap code in; the box already says it is code."""
    return chr(10).join(l for l in text.strip().splitlines() if not l.strip().startswith("```")).strip()


def _beat(x: int, tall: bool = False) -> str:
    top = 4 if tall else 14
    return (f"L{x - 26} 46 L{x - 17} 39 L{x - 9} 46 L{x - 5} 46 L{x} {top} L{x + 6} 62 "
            f"L{x + 11} 46 L{x + 20} 46 L{x + 28} 41 L{x + 36} 46")


def _trace(alarm: bool) -> str:
    """A heartbeat line with one beat per stage; with findings the findings beat spikes and is redrawn in coral."""
    d = "M0 46 " + " ".join(_beat(x, tall=alarm and i == 3) for i, x in enumerate(_STEPS_X)) + " L1000 46"
    x = _STEPS_X[3]
    spike = f'<path class="alarm" d="M{x - 26} 46 {_beat(x, tall=True)}"/>' if alarm else ""
    svg = '<svg viewBox="0 0 1000 70" preserveAspectRatio="none" aria-hidden="true">'
    return (f'{svg}<path class="base" d="{d}"/></svg>'
            f'<div class="livewrap">{svg}<path class="live" d="{d}"/>{spike}</svg></div>')


def to_html(findings: list[Finding], model: str = "", errors: list[str] | None = None,
            title: str = "aireview report", *, chunks=None, elapsed: float | None = None,
            cached: int = 0, rules: int = 0, source: str = "") -> str:
    """One standalone page. With `chunks` (the reviewed diff) it shows the flagged code too."""
    esc = html.escape
    errors = errors or []
    now = _dt.datetime.now().strftime("%d %b %Y, %H:%M")
    rank = {s: i for i, s in enumerate(SEVERITIES)}           # high first
    rows = _code_rows(chunks)
    files = list(dict.fromkeys([c.path for c in chunks or []] + [f.file for f in findings]))
    by_file = {p: sorted((f for f in findings if f.file == p), key=lambda f: (f.line or 0, rank[f.severity]))
               for p in files}
    counts = {s: sum(1 for f in findings if f.severity == s) for s in SEVERITIES}
    n = len(findings)
    tags: dict[int, str] = {}
    for p in files:
        for f in by_file[p]:
            tags[id(f)] = f"{len(tags) + 1:02d}"

    def worst(fs: list[Finding]) -> str:
        return min((f.severity for f in fs), key=rank.get) if fs else ""

    def plural(k: int, word: str) -> str:
        return f"{k} {word}{'' if k == 1 else 's'}"

    # header
    scope = ("pull request" if source.startswith("PR") else "staged changes" if source == "--staged"
             else "working changes" if source == "working tree" else "changes")
    head = f"{plural(n, 'finding')} in your {scope}" if n else f"No findings in your {scope}"
    head = " ".join(f'<span class="wd">{esc(w)}</span>' for w in head.split())
    took = f" · {elapsed:.1f} s" if elapsed is not None else ""
    bits = ["Examination complete", plural(len(files), "file") + took] + ([esc(source)] if source else [])
    status = f'<div class="status reveal"><span class="dot"></span><span>{" · ".join(bits)}</span></div>'
    sub_bits = ([f"Model {esc(model)}"] if model else []) + \
               ([f"{plural(rules, 'team rule')} applied"] if rules else []) + [esc(now)]
    sub = f'<p class="sub reveal">{" · ".join(sub_bits)}</p>'
    colour = {"high": "var(--high)", "medium": "var(--medium)", "low": "var(--low)"}
    rings = "".join(
        f'<div class="ring reveal" style="--c:{colour[s]}"><span class="rv"><svg viewBox="0 0 42 42">'
        f'<circle class="bg" cx="21" cy="21" r="18"/><circle class="fg" cx="21" cy="21" r="18" stroke="{colour[s]}" '
        f'stroke-dasharray="113.1" stroke-dashoffset="{113.1 * (1 - counts[s] / n):.1f}" data-off="{113.1 * (1 - counts[s] / n):.1f}"/>'
        f'</svg><i class="ping"></i></span><div><b data-n="{counts[s]}">{counts[s]}</b>{s.capitalize()}</div></div>'
        for s in SEVERITIES) if n else ""

    # the examination: heartbeat through the stages, then one line per file
    exam = ""
    if files:
        n_chunks = len(chunks) if chunks is not None else None
        checked = None if n_chunks is None else max(0, n_chunks - len(errors))
        stages = [("Diff", len(files), "files changed"),
                  ("Chunks", n_chunks, f"{cached} from cache" if cached else "sent for review"),
                  ("Model", checked, f"checked by {model}" if model else "checked"),
                  ("Findings", n, "found"),
                  ("Report", n, "written here")]
        steps = "".join(f'<div class="step"><b>{name}</b><strong{"" if v is None else f" data-n={chr(34)}{v}{chr(34)}"}>'
                        f'{"-" if v is None else v}</strong><span>{esc(text)}</span></div>' for name, v, text in stages)
        shown = files if len(files) <= _SPECIMENS else files[:_SPECIMENS - 1]
        specs = []
        for p in shown:
            fs = by_file[p]
            w = worst(fs)
            res = plural(len(fs), "finding") if fs else "clear"
            specs.append(f'<li class="spec{f" sev-{w}" if w else ""}"><span class="name" title="{esc(p)}">{esc(p)}</span>'
                         f'<span class="bar"><i></i><u></u></span><span class="res">{res}</span></li>')
        if len(files) > len(shown):
            rest = files[len(shown):]
            k = sum(len(by_file[p]) for p in rest)
            w = worst([f for p in rest for f in by_file[p]])
            specs.append(f'<li class="spec{f" sev-{w}" if w else ""}"><span class="name">+{len(rest)} more files</span>'
                         f'<span class="bar"><i></i><u></u></span><span class="res">{plural(k, "finding") if k else "clear"}</span></li>')
        exam = (f'<section class="exam glass reveal"><h2><span>The examination</span><span>diff to report</span></h2>'
                f'<div class="trace">{_trace(n > 0)}<i class="rider"></i></div><div class="steps">{steps}</div>'
                f'<ul class="specimens">{"".join(specs)}</ul></section>')

    # one section per file with findings: its flagged code and a diagnosis per finding
    sections, clear = [], []
    for p in files:
        fs = by_file[p]
        if not fs:
            clear.append(p)
            continue
        code = rows.get(p, {})
        flagged = {f.line for f in fs if f.line in code}
        slide = ""
        if flagged:
            out = []
            for ln in _excerpt(code, flagged):
                if ln is None:
                    out.append('<div class="ln gap"><span class="n"></span><span></span><span>...</span><span></span></div>')
                    continue
                text, added = code[ln]
                here = [f for f in fs if f.line == ln]
                nos = " ".join(tags[id(f)] for f in here)
                marks = "".join(f'<span class="mk {f.severity}" data-no="{tags[id(f)]}">{tags[id(f)]}</span>' for f in here)
                body = text.lstrip()
                out.append(f'<div class="ln{f" flag {worst(here)}" if here else ""}"{f" data-nos={chr(34)}{nos}{chr(34)}" if nos else ""}>'
                           f'<span class="n">{ln}</span><span class="a">{"+" if added else ""}</span>'
                           f'<span class="t"><span class="ind">{esc(text[: len(text) - len(body)])}</span>'
                           f'<span class="w">{esc(body) or " "}</span></span><span class="marks">{marks}</span></div>')
            slide = f'<div class="slide glass"><div class="code">{"".join(out)}</div></div>'
        cards = []
        for f in fs:
            where = f"line {f.line}" if f.line else "line ?"
            fix = f'<b class="rx in">Prescribed fix</b><pre class="in">{esc(_unfence(f.suggestion))}</pre>' if f.suggestion else ""
            cards.append(f'<article class="dxc {f.severity}" data-no="{tags[id(f)]}">'
                         f'<div class="dh in"><span class="sev">Diagnosis · {f.severity}</span>'
                         f'<span class="where">{where} · {tags[id(f)]}</span></div>'
                         f'<h3 class="in">{_inline(f.title)}</h3>'
                         f'{f"<p class=in>{_inline(f.explanation)}</p>" if f.explanation else ""}{fix}</article>')
        sections.append(f'<section class="file"><div class="fhead reveal"><span class="fname">{esc(p)}</span>'
                        f'<span class="fcount">{plural(len(fs), "finding")}</span></div>'
                        f'<div class="fgrid{"" if slide else " solo"}">{slide}<div class="dx">{"".join(cards)}</div></div></section>')

    clear_html = ""
    if clear and findings:
        clear_html = ('<div class="clear reveal"><b>Clear</b>' +
                      "".join(f"<span>{esc(p)}</span>" for p in clear) + "</div>")
    warn = ('<section class="warn glass reveal"><h4>Warnings</h4><ul>' +
            "".join(f"<li>{esc(e)}</li>" for e in errors) + "</ul></section>") if errors else ""

    high = counts["high"]
    if not findings:
        verdict = ('<section class="verdict clean reveal"><i class="glow"></i><b>No problems found.</b>'
                   f'<span>Every changed file came back clear{f", checked by {esc(model)}" if model else ""}.</span></section>')
    else:
        lead = f"Treat the {plural(high, 'high finding')} first." if high else "Nothing high-severity."
        rest = n - high
        tail = (f"The other {rest} {'is' if rest == 1 else 'are'} advice." if high and rest
                else "Everything here is advice." if not high else "")
        verdict = f'<section class="verdict reveal"><i class="glow"></i><b>{lead}</b><span>{tail}</span></section>'

    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{esc(title)}</title>"
            '<script>document.documentElement.classList.add("js")</script>'
            '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
            f'<link href="{_FONTS}" rel="stylesheet" media="print" onload="this.media=\'all\'">'
            f"<style>{_asset('report.css')}</style></head><body><i class=\"sweep\"></i><div class=\"wrap\">"
            f'<header>{status}<h1>{head}</h1>{sub}<div class="rings">{rings}</div></header>'
            f'{exam}{"".join(sections)}{clear_html}{warn}{verdict}'
            f'<p class="foot">aireview {__version__} · <a href="{INFO_URI}">{INFO_URI}</a></p>'
            f"</div><script>{_asset('report.js')}</script></body></html>")


def write_html(path: str, findings: list[Finding], model: str = "", errors: list[str] | None = None,
               **details) -> None:
    """details: chunks, elapsed, cached, rules, source (see to_html)."""
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(to_html(findings, model, errors, **details))
