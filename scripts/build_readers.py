#!/usr/bin/env python3
"""Single-source reader builder (`scripts/build_readers.py`).

Uses `BilingualReader.html` as the canonical source of truth and injects
`templates/cloud_overlay.html` + `window.__cloudReaderHooks` to generate
`cloud_reader.html` with zero manual copy-paste drift.

Google Apps Script (`HtmlService`) Compatibility:
  GAS `HtmlService` runs a legacy server-side JS comment stripper over inline
  `<script>` tags that does not understand ES6 template literals (backticks).
  Minified vendor libraries (`pdf.js`, `DOMPurify`, `KaTeX`, `marked`) contain
  URLs like `` `http://${t}` `` or `` `http://www.w3.org/...` `` inside backticks,
  which GAS truncates into `SyntaxError: Unexpected end of input`.
  To guarantee 100% immunity in GAS `HtmlService`, this compiler armors every
  `<script>` block from `BilingualReader.html` as URL-safe Base64 inside hidden
  `<div>` containers (containing only `[A-Za-z0-9-_=]`) and executes them in
  order via a tiny pure-ES5 bootstrapper (zero backticks, zero comments).

Usage:
  python3 scripts/build_readers.py --cloud-out ../cloud-bilingual-reader/cloud_reader.html
  python3 scripts/build_readers.py --cloud-out ../cloud-bilingual-reader/cloud_reader.html --check
"""

from __future__ import annotations

import argparse
import base64
import re
import sys
from pathlib import Path

HOOK_ANCHOR = "      // 10. Draggable Resizer"
HOOK_SNIPPET = """      async function loadPdfBytes(typedArray, fileName) {
        state.pdfDoc = await pdfjsLib.getDocument({ data: typedArray }).promise;
        state.currentPage = 1;
        pdfStatus.textContent = fileName || "Google Drive PDF";
        pdfStatus.classList.add("loaded");
        if (state.viewMode === "fit-page") {
          state.pdfScale = await computeFitPageScale();
        }
        await renderPDF();
        renderThumbnails();
        renderOutline();
      }
      window.__cloudReaderHooks = { loadPdfBytes, loadMarkdownText };

"""
BODY_CLOSE_ANCHOR = "\n</body>"
INLINE_SCRIPT_RE = re.compile(r"<script>([\s\S]*?)</script>")
PDF_WORKER_RE = re.compile(r'const\s+PDF_WORKER_B64\s*=\s*"([A-Za-z0-9+/=\s]+)";')

GAS_BOOTSTRAP_SCRIPT = """<script>
(function () {
  "use strict";
  var curScript = document.currentScript;
  var curNonce = (curScript && curScript.nonce) ? curScript.nonce : "";
  var nodes = document.querySelectorAll("div[data-gas-script-b64]");
  var decoder = typeof TextDecoder !== "undefined" ? new TextDecoder("utf-8") : null;
  var activeName = "";
  function onBootError(ev) {
    if (!window.__cloudReaderBootError) {
      var msg = (ev && ev.message) ? ev.message : "Unknown script error";
      window.__cloudReaderBootError = (activeName ? (activeName + ": ") : "") + msg;
    }
  }
  window.addEventListener("error", onBootError);
  try {
    for (var i = 0; i < nodes.length; i++) {
      var node = nodes[i];
      activeName = node.getAttribute("data-gas-script-b64") || ("bundle-" + i);
      var raw = (node.textContent || "").replace(/\\s+/g, "").replace(/-/g, "+").replace(/_/g, "/");
      var bin = atob(raw);
      var bytes = new Uint8Array(bin.length);
      for (var j = 0; j < bin.length; j++) {
        bytes[j] = bin.charCodeAt(j);
      }
      var code = decoder ? decoder.decode(bytes) : decodeURIComponent(escape(bin));
      var el = document.createElement("script");
      if (curNonce) {
        el.setAttribute("nonce", curNonce);
      }
      el.textContent = code;
      document.head.appendChild(el);
      node.textContent = "";
    }
  } catch (err) {
    window.__cloudReaderBootError = (activeName ? (activeName + ": ") : "") + (err && err.message ? err.message : String(err));
  } finally {
    window.removeEventListener("error", onBootError);
  }
})();
</script>"""


def _armor_inline_scripts_for_gas(html: str) -> str:
    """Encode inline <script> blocks from BilingualReader.html as URL-safe Base64 hidden divs."""
    matches = list(INLINE_SCRIPT_RE.finditer(html))
    if not matches:
        raise ValueError("No inline <script> blocks found in BilingualReader.html")

    parts: list[str] = []
    last_end = 0
    labels = ["katex", "marked", "pdfjs", "dompurify", "reader-app"]

    for idx, m in enumerate(matches):
        parts.append(html[last_end : m.start()])
        script_body = m.group(1)
        label = labels[idx] if idx < len(labels) else f"bundle-{idx}"

        worker_div = ""
        wm = PDF_WORKER_RE.search(script_body)
        if wm:
            raw_worker_b64 = re.sub(r"\s+", "", wm.group(1))
            urlsafe_worker_b64 = raw_worker_b64.replace("+", "-").replace("/", "_")
            worker_div = (
                f'<div hidden id="gas-pdf-worker-b64">{urlsafe_worker_b64}</div>\n  '
            )
            script_body = (
                script_body[: wm.start()]
                + 'const PDF_WORKER_B64 = ((document.getElementById("gas-pdf-worker-b64") || {}).textContent || "").replace(/\\s+/g, "").replace(/-/g, "+").replace(/_/g, "/");'
                + script_body[wm.end() :]
            )

        encoded = base64.urlsafe_b64encode(script_body.encode("utf-8")).decode("ascii")
        parts.append(
            f'{worker_div}<div hidden data-gas-script-b64="{label}">{encoded}</div>'
        )
        last_end = m.end()

    parts.append("\n  " + GAS_BOOTSTRAP_SCRIPT)
    parts.append(html[last_end:])
    return "".join(parts)


def build_cloud_reader_html(base_html: str, overlay_html: str) -> str:
    """Compile cloud_reader.html deterministically from BilingualReader.html + cloud_overlay.html."""
    if HOOK_ANCHOR not in base_html:
        raise ValueError(f"Expected hook anchor {HOOK_ANCHOR!r} not found in BilingualReader.html")
    if BODY_CLOSE_ANCHOR not in base_html:
        raise ValueError("Expected closing </body> tag not found in BilingualReader.html")

    out = base_html
    if "window.__cloudReaderHooks" not in out:
        out = out.replace(HOOK_ANCHOR, HOOK_SNIPPET + HOOK_ANCHOR, 1)

    out = _armor_inline_scripts_for_gas(out)

    idx = out.rindex(BODY_CLOSE_ANCHOR)
    out = out[:idx] + "\n\n" + overlay_html.rstrip("\n") + out[idx:]
    return out


def main(argv: list[str] | None = None) -> int:
    repo_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="Build cloud_reader.html from canonical BilingualReader.html")
    parser.add_argument(
        "--base",
        type=Path,
        default=repo_root / "BilingualReader.html",
        help="Path to canonical offline BilingualReader.html",
    )
    parser.add_argument(
        "--overlay",
        type=Path,
        default=repo_root / "templates" / "cloud_overlay.html",
        help="Path to Cloud Drive OAuth overlay template",
    )
    parser.add_argument(
        "--cloud-out",
        type=Path,
        default=repo_root.parent / "cloud-bilingual-reader" / "cloud_reader.html",
        help="Output path for compiled cloud_reader.html",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify that --cloud-out matches freshly compiled output without writing",
    )
    args = parser.parse_args(argv)

    base_html = args.base.read_text(encoding="utf-8")
    overlay_html = args.overlay.read_text(encoding="utf-8")
    compiled = build_cloud_reader_html(base_html, overlay_html)

    if args.check:
        if not args.cloud_out.exists():
            print(f"MISSING: {args.cloud_out}", file=sys.stderr)
            return 1
        existing = args.cloud_out.read_text(encoding="utf-8")
        if existing != compiled:
            print(f"DRIFT DETECTED: {args.cloud_out} differs from canonical build!", file=sys.stderr)
            return 1
        print(f"OK: {args.cloud_out} matches canonical BilingualReader.html + cloud_overlay.html")
        return 0

    args.cloud_out.parent.mkdir(parents=True, exist_ok=True)
    args.cloud_out.write_text(compiled, encoding="utf-8")
    print(f"Built {args.cloud_out} ({len(compiled.encode('utf-8'))} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
