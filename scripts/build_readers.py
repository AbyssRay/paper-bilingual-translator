#!/usr/bin/env python3
"""Single-source reader builder (`scripts/build_readers.py`).

Uses `BilingualReader.html` as the canonical source of truth and injects
`templates/cloud_overlay.html` + `window.__cloudReaderHooks` to generate
`cloud_reader.html` with zero manual copy-paste drift.

Usage:
  python3 scripts/build_readers.py --cloud-out ../cloud-bilingual-reader/cloud_reader.html
  python3 scripts/build_readers.py --cloud-out ../cloud-bilingual-reader/cloud_reader.html --check
"""

from __future__ import annotations

import argparse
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


def build_cloud_reader_html(base_html: str, overlay_html: str) -> str:
    """Compile cloud_reader.html deterministically from BilingualReader.html + cloud_overlay.html."""
    if HOOK_ANCHOR not in base_html:
        raise ValueError(f"Expected hook anchor {HOOK_ANCHOR!r} not found in BilingualReader.html")
    if BODY_CLOSE_ANCHOR not in base_html:
        raise ValueError("Expected closing </body> tag not found in BilingualReader.html")

    out = base_html
    if "window.__cloudReaderHooks" not in out:
        out = out.replace(HOOK_ANCHOR, HOOK_SNIPPET + HOOK_ANCHOR, 1)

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
