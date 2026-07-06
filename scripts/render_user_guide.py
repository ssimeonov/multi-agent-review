#!/usr/bin/env python3
"""Render the user guide Markdown to a deterministic, self-contained HTML file.

Single source of the rendering logic. It is used two ways:

* `scripts/build-user-guide.sh` calls this module's `main()` to (re)generate
  `skills/multi-review/references/USER-GUIDE.html` from `USER-GUIDE.md`.
* `src/multi_agent_review/tests/test_user_guide_drift.py` imports `render()`
  in-process to regenerate the HTML from the committed Markdown and diff it
  against the committed HTML, failing on drift.

Determinism is a hard requirement: the output must be byte-identical across runs
on the same input (no timestamps, no ordering nondeterminism), or the drift
check is meaningless. Python-Markdown is deterministic given the same version
and extension set; the Markdown version is pinned in pyproject.toml's dev group.

Mermaid handling: fenced ```mermaid blocks are emitted as `<pre class="mermaid">`
(with their source HTML-escaped) so the bundled Mermaid script renders them in a
browser. This is wired now so later diagram work only edits the Markdown.
"""

from __future__ import annotations

import html
import re
import sys
from pathlib import Path

import markdown

# tests/ callers pass explicit paths; the CLI entry point uses these defaults.
_REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MD = _REPO_ROOT / "skills" / "multi-review" / "references" / "USER-GUIDE.md"
DEFAULT_HTML = _REPO_ROOT / "skills" / "multi-review" / "references" / "USER-GUIDE.html"

# Pinned so the generated HTML is stable; a change here is an intentional
# format change that must be committed together with a regenerated HTML file.
MARKDOWN_EXTENSIONS = ("fenced_code", "tables", "toc", "attr_list", "sane_lists")

# Matches a fenced ```mermaid block and captures its body. Non-greedy body,
# DOTALL so multi-line diagrams are captured whole.
_MERMAID_BLOCK = re.compile(
    r"^```mermaid[ \t]*\n(.*?)\n```[ \t]*$",
    re.DOTALL | re.MULTILINE,
)

_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>@@TITLE@@</title>
<style>
:root { color-scheme: light dark; }
body {
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica,
    Arial, sans-serif;
  line-height: 1.6;
  max-width: 46rem;
  margin: 2rem auto;
  padding: 0 1rem;
  color: #1b1f23;
  background: #ffffff;
}
h1, h2, h3, h4 { line-height: 1.25; margin-top: 1.6em; }
h1 { border-bottom: 1px solid #d0d7de; padding-bottom: .3em; }
h2 { border-bottom: 1px solid #d0d7de; padding-bottom: .2em; }
a { color: #0969da; }
code {
  font-family: ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace;
  background: rgba(175, 184, 193, 0.2);
  padding: .15em .35em;
  border-radius: 4px;
  font-size: 90%;
}
pre {
  background: #f6f8fa;
  padding: 1rem;
  overflow: auto;
  border-radius: 6px;
}
pre code { background: none; padding: 0; }
pre.mermaid { background: none; text-align: center; }
table { border-collapse: collapse; }
th, td { border: 1px solid #d0d7de; padding: .4em .8em; }
blockquote {
  margin: 0;
  padding: 0 1em;
  color: #57606a;
  border-left: .25em solid #d0d7de;
}
@media (prefers-color-scheme: dark) {
  body { color: #c9d1d9; background: #0d1117; }
  h1, h2 { border-bottom-color: #30363d; }
  a { color: #58a6ff; }
  code { background: rgba(110, 118, 129, 0.4); }
  pre { background: #161b22; }
  th, td { border-color: #30363d; }
  blockquote { color: #8b949e; border-left-color: #30363d; }
}
</style>
</head>
<body>
@@BODY@@
<!-- Mermaid renders the <pre class="mermaid"> blocks above. Loaded from a CDN,
     so diagrams require network access when the page is opened in a browser;
     the rest of the guide reads fine offline. Pinned to the v11 major line for
     stable rendering. -->
<script src="https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.min.js"></script>
<script>mermaid.initialize({ startOnLoad: true });</script>
</body>
</html>
"""


def _extract_title(md_text: str) -> str:
    for line in md_text.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return "User Guide"


def render(md_text: str) -> str:
    """Render guide Markdown to a full HTML document string. Deterministic."""
    placeholders: list[str] = []

    def _stash(match: re.Match[str]) -> str:
        source = match.group(1)
        escaped = html.escape(source, quote=False)
        placeholders.append(f'<pre class="mermaid">\n{escaped}\n</pre>')
        # Use a plain-text token that Markdown passes through untouched (it is a
        # paragraph of its own) and that cannot collide with document content.
        return f"MERMAIDPLACEHOLDER{len(placeholders) - 1}ENDMERMAID"

    stashed = _MERMAID_BLOCK.sub(_stash, md_text)

    converter = markdown.Markdown(
        extensions=list(MARKDOWN_EXTENSIONS),
        output_format="html",
    )
    body = converter.convert(stashed)

    for index, block in enumerate(placeholders):
        token = f"MERMAIDPLACEHOLDER{index}ENDMERMAID"
        # Markdown wraps the lone token in <p>...</p>; swap the whole paragraph.
        body = body.replace(f"<p>{token}</p>", block)
        body = body.replace(token, block)

    return (
        _HTML_TEMPLATE.replace("@@TITLE@@", html.escape(_extract_title(md_text)))
        .replace("@@BODY@@", body)
    )


def build(md_path: Path = DEFAULT_MD, html_path: Path = DEFAULT_HTML) -> str:
    md_text = md_path.read_text(encoding="utf-8")
    output = render(md_text)
    html_path.write_text(output, encoding="utf-8")
    return output


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    md_path = Path(args[0]) if len(args) >= 1 else DEFAULT_MD
    html_path = Path(args[1]) if len(args) >= 2 else DEFAULT_HTML
    build(md_path, html_path)
    print(f"wrote {html_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
