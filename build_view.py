#!/usr/bin/env python3
"""Inline the console view's css/js into index.html.

AstrBot serves view assets over path-token URLs; on some builds the entry
``content_path`` lacks the trailing slash before its query string, which breaks
relative asset resolution inside the iframe. Inlining everything into the entry
HTML makes the view immune to that. Edit ``style.css`` / ``app.js`` here, then
run ``python build_view.py`` to regenerate ``views/console/index.html``.
"""

from __future__ import annotations

import pathlib

ROOT = pathlib.Path(__file__).parent
VIEW = ROOT / "views" / "console"

MARKER_START = "<!-- built: inline css/js (regenerate with build_view.py) -->"
TEMPLATE = """<!doctype html>
<html lang="zh-CN">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>MCC 控制台</title>
    {marker}
    <style>
{css}
    </style>
  </head>
  <body>
{body}
    <script type="module">
{js}
    </script>
  </body>
</html>
"""


def extract_body(source_html: str) -> str:
    if "<body>" in source_html:
        start = source_html.index("<body>") + len("<body>")
        end = source_html.rindex("</body>")
        return source_html[start:end].strip()
    return source_html.strip()


def main() -> None:
    css = (VIEW / "style.css").read_text(encoding="utf-8").strip()
    js = (VIEW / "app.js").read_text(encoding="utf-8").strip()
    body = extract_body((VIEW / "index.body.html").read_text(encoding="utf-8"))
    html = TEMPLATE.format(marker=MARKER_START, css=css, body=body, js=js)
    (VIEW / "index.html").write_text(html, encoding="utf-8", newline="\n")
    print(f"views/console/index.html written ({len(html)} bytes)")


if __name__ == "__main__":
    main()
