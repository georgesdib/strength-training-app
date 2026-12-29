#!/usr/bin/env python3
"""Render the Rust resolver rustdoc HTML as a PDF and expose its page collector.

The Rust workspace generates rustdoc HTML with `cargo doc --no-deps` below
`rust/target/doc/`. This server-owned utility renders those pages as a standalone
searchable PDF and provides the single rustdoc page collector used by the
portfolio's combined documentation PDF (`scripts/docs_pdf.py`) so both outputs
cover the same Rust API pages.

Run from the server repository root (or pass the checkout root):

    cargo doc --manifest-path rust/Cargo.toml --no-deps --locked
    python3 tools/rustdocs_pdf.py                 # write dist/rustdocs.pdf
    python3 tools/rustdocs_pdf.py --list          # inspect the pages
    python3 tools/rustdocs_pdf.py --crate resolver_core
    python3 tools/rustdocs_pdf.py -o build/rustdocs.pdf

From the portfolio checkout root:

    python3 strength-training-app/tools/rustdocs_pdf.py --root .

Rendering needs WeasyPrint and its native libraries; install the server's docs
extra (`cd strength-training-app && .venv/bin/python -m pip install -e '.[docs]'`)
or the portfolio's `scripts/requirements-docs.txt`.
"""

from __future__ import annotations

import argparse
import html
import posixpath
import re
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from urllib.parse import unquote, urlsplit

SERVER_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = SERVER_ROOT / "dist" / "rustdocs.pdf"
DEFAULT_TITLE = "Strength App Rust API reference"
RUST_API_RELATIVE = Path("rust") / "target" / "doc"
RUST_CRATES = ("resolver_core", "resolver_cli")

HTML_TAG_RE = re.compile(r"<[^>]+>")
ID_RE = re.compile(r'\bid="([^"]+)"')
HREF_RE = re.compile(r'href="([^"]+)"')
SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
RUSTDOC_MAIN_SECTION_RE = re.compile(
    r'<section\b[^>]*\bid="main-content"[^>]*>', re.IGNORECASE
)
RUSTDOC_MAIN_RE = re.compile(r"<main\b[^>]*>", re.IGNORECASE)
RUSTDOC_MAIN_HEADING_RE = re.compile(
    r'<div\b[^>]*class="[^"]*\bmain-heading\b[^"]*"[^>]*>', re.IGNORECASE
)
RUSTDOC_TOOLBAR_RE = re.compile(
    r"<rustdoc-toolbar\b[^>]*>.*?</rustdoc-toolbar>", re.IGNORECASE | re.DOTALL
)
RUSTDOC_BUTTON_RE = re.compile(
    r"<button\b[^>]*>.*?</button>", re.IGNORECASE | re.DOTALL
)
RUSTDOC_SRC_LINK_RE = re.compile(
    r'<a\b[^>]*class="[^"]*\bsrc\b[^"]*"[^>]*>.*?</a>',
    re.IGNORECASE | re.DOTALL,
)
RUSTDOC_ANCHOR_RE = re.compile(
    r'<a\b[^>]*class="[^"]*\banchor\b[^"]*"[^>]*>.*?</a>',
    re.IGNORECASE | re.DOTALL,
)
RUSTDOC_HIDDEN_SUMMARY_RE = re.compile(
    r'<summary\b[^>]*class="[^"]*\bhideme\b[^"]*"[^>]*>.*?</summary>',
    re.IGNORECASE | re.DOTALL,
)
RUSTDOC_SYMBOL_PREFIXES = (
    "struct.",
    "enum.",
    "fn.",
    "trait.",
    "type.",
    "constant.",
    "static.",
    "macro.",
    "union.",
    "primitive.",
    "keyword.",
    "derive.",
)


@dataclass(frozen=True)
class RustApiPage:
    """One rustdoc page ready to embed in the combined or standalone PDF."""

    key: str
    title: str
    group: str
    source: str
    body_html: str
    repo_key: str = "server"

    @property
    def section_id(self) -> str:
        """Return the HTML id used for the page's PDF anchor."""
        return f"api-{self.key}"


def _slug(text: str) -> str:
    """Return a lowercase, hyphen-separated slug for *text*."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _text_of(fragment: str) -> str:
    """Return the plain text of an HTML fragment, whitespace-normalised."""
    return " ".join(html.unescape(HTML_TAG_RE.sub(" ", fragment)).split())


def _inner_tag(page: str, tag: str, pattern: re.Pattern[str]) -> str:
    """Return the contents of the first *tag* matched by *pattern*, balancing nesting."""
    match = pattern.search(page)
    if match is None:
        return ""
    start = match.end()
    depth = 1
    tag_re = re.compile(rf"<{tag}\b|</{tag}\s*>", re.IGNORECASE)
    for found in tag_re.finditer(page, start):
        depth += -1 if found.group(0).startswith("</") else 1
        if depth == 0:
            return page[start : found.start()]
    return page[start:]


def _strip_element(text: str, tag: str, pattern: re.Pattern[str]) -> str:
    """Remove every element of *tag* matched by *pattern*, including its closing tag."""
    tag_re = re.compile(rf"<{tag}\b|</{tag}\s*>", re.IGNORECASE)
    while True:
        match = pattern.search(text)
        if match is None:
            return text
        depth = 1
        end = None
        for found in tag_re.finditer(text, match.end()):
            depth += -1 if found.group(0).startswith("</") else 1
            if depth == 0:
                end = found.end()
                break
        if end is None:
            return text
        text = text[: match.start()] + text[end:]


def _strip_rustdoc_section(body: str, section_id: str) -> str:
    """Remove one rustdoc diagnostics section such as auto/blanket trait implementations."""
    heading_re = re.compile(
        rf'<h2\b[^>]*\bid="{re.escape(section_id)}"[^>]*>', re.IGNORECASE
    )
    while True:
        match = heading_re.search(body)
        if match is None:
            return body
        next_heading = re.search(r"<h2\b", body[match.end() :], re.IGNORECASE)
        end = match.end() + next_heading.start() if next_heading else len(body)
        body = body[: match.start()] + body[end:]


def _prefix_ids(body: str, key: str) -> str:
    """Prefix every HTML id so ids stay unique across the bundle."""
    return ID_RE.sub(lambda match: f'id="{key}-{match.group(1)}"', body)


def _rustdoc_title(page: str, fallback: str) -> str:
    """Return a concise page title from a rustdoc HTML document."""
    title_match = re.search(r"<title\b[^>]*>(.*?)</title>", page, re.IGNORECASE | re.DOTALL)
    if title_match:
        title = _text_of(title_match.group(1))
        title = re.sub(r"\s+-\s+Rust\s*$", "", title).strip()
        if " in " in title:
            title = title.rsplit(" in ", 1)[0].strip()
        if title:
            return title
    heading_match = re.search(r"<h1\b[^>]*>(.*?)</h1>", page, re.IGNORECASE | re.DOTALL)
    if heading_match:
        heading = _text_of(heading_match.group(1)).replace("Copy item path", "").strip()
        heading = re.sub(
            r"^(Crate|Struct|Enum|Function|Module|Trait|Type|Constant|Static|Macro|Union|Primitive)\s+",
            "",
            heading,
        )
        if heading:
            return heading.strip()
    return fallback


def _rustdoc_body(page: str) -> str:
    """Extract the printable content of a rustdoc page and drop its chrome."""
    body = _inner_tag(page, "section", RUSTDOC_MAIN_SECTION_RE)
    if not body.strip():
        body = _inner_tag(page, "main", RUSTDOC_MAIN_RE)
    if not body.strip():
        return ""
    body = _strip_element(body, "div", RUSTDOC_MAIN_HEADING_RE)
    body = RUSTDOC_TOOLBAR_RE.sub("", body)
    body = RUSTDOC_BUTTON_RE.sub("", body)
    body = RUSTDOC_SRC_LINK_RE.sub("", body)
    body = RUSTDOC_ANCHOR_RE.sub("", body)
    body = RUSTDOC_HIDDEN_SUMMARY_RE.sub("", body)
    # Rustdoc wraps implementation details in collapsed <details> elements; print
    # their content instead of letting the PDF renderer hide everything but the summary.
    body = re.sub(r"<details\b[^>]*>", "<div>", body, flags=re.IGNORECASE)
    body = re.sub(r"</details\s*>", "</div>", body, flags=re.IGNORECASE)
    body = re.sub(r"<summary\b[^>]*>", '<div class="summary">', body, flags=re.IGNORECASE)
    body = re.sub(r"</summary\s*>", "</div>", body, flags=re.IGNORECASE)
    # Automatic and blanket trait implementations are rustdoc boilerplate, not
    # project API documentation; omit them so the printed bundle stays useful.
    body = _strip_rustdoc_section(body, "synthetic-implementations")
    body = _strip_rustdoc_section(body, "blanket-implementations")
    return body


def _rustdoc_paths(crate_dir: Path) -> list[str]:
    """Return printable rustdoc page paths relative to one crate's doc directory."""
    paths = [
        path.relative_to(crate_dir).as_posix()
        for path in crate_dir.rglob("*.html")
        if path.name != "all.html"
    ]
    return sorted(paths, key=lambda relative: (relative != "index.html", relative))


def _is_rustdoc_symbol_path(relative: str) -> bool:
    """Return whether a rustdoc page documents an individual symbol rather than a crate/module."""
    name = relative.rpartition("/")[2]
    return name != "index.html" and name.startswith(RUSTDOC_SYMBOL_PREFIXES)


def _rewrite_rustdoc_links(
    body: str, source_relative: str, source_key: str, pages: dict[str, str]
) -> str:
    """Point links between rustdoc pages at their internal PDF anchors."""

    def replace(match: re.Match[str]) -> str:
        target = match.group(1)
        if target.startswith("#"):
            return f'href="#{source_key}-{target[1:]}"'
        if target.startswith("//") or SCHEME_RE.match(target):
            return match.group(0)
        parsed = urlsplit(target)
        path_part = unquote(parsed.path)
        if not path_part:
            if parsed.fragment:
                return f'href="#{source_key}-{parsed.fragment}"'
            return match.group(0)
        if path_part.startswith("/"):
            resolved = posixpath.normpath(path_part.lstrip("/"))
        else:
            resolved = posixpath.normpath(
                posixpath.join(posixpath.dirname(source_relative), path_part)
            )
        destination = pages.get(resolved)
        if destination is None:
            return match.group(0)
        anchor = f"-{parsed.fragment}" if parsed.fragment else ""
        return f'href="#{destination}{anchor}"'

    return HREF_RE.sub(replace, body)


def _rustdoc_crates(doc_dir: Path, crates: tuple[str, ...] | list[str] | None) -> list[str]:
    """Return the crate directories to include from a rustdoc output directory."""
    if crates is not None:
        return list(crates)
    found = {
        child.name
        for child in doc_dir.iterdir()
        if child.is_dir() and (child / "index.html").is_file()
    }
    ordered = [name for name in RUST_CRATES if name in found]
    ordered.extend(sorted(found - set(ordered)))
    return ordered


def _default_rustdoc_dir(root: Path) -> Path:
    """Return the conventional rustdoc directory below a server or portfolio root."""
    candidates = (
        Path(root) / RUST_API_RELATIVE,
        Path(root) / "strength-training-app" / RUST_API_RELATIVE,
    )
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return candidates[0]


def collect_rust_pages(
    root: Path = SERVER_ROOT,
    include_symbols: bool = True,
    rustdoc_dir: Path | str | None = None,
    crates: tuple[str, ...] | list[str] | None = None,
) -> list[RustApiPage]:
    """Return the rustdoc pages from a rendered Rust reference.

    Rustdoc writes one HTML page per crate, module and public item below
    'rust/target/doc/' (or *rustdoc_dir* when given). Navigation, source links,
    permalinks and rustdoc post-processing boilerplate are dropped, IDs are
    prefixed and links between rustdoc pages become internal PDF links. Every
    page is included by default; pass 'include_symbols=False' to omit individual
    item pages and keep only crate and module pages.
    """
    root = Path(root)
    if rustdoc_dir is not None:
        doc_dir = Path(rustdoc_dir)
        if not doc_dir.is_absolute():
            doc_dir = root / doc_dir
    else:
        doc_dir = _default_rustdoc_dir(root)
    if not doc_dir.is_dir():
        return []

    crate_names = _rustdoc_crates(doc_dir, crates)
    entries: list[tuple[str, str, Path, str, str, str]] = []
    keys: dict[str, str] = {}
    used_keys: set[str] = set()
    for crate in crate_names:
        crate_dir = doc_dir / crate
        if not crate_dir.is_dir():
            continue
        for relative in _rustdoc_paths(crate_dir):
            if not include_symbols and _is_rustdoc_symbol_path(relative):
                continue
            source_relative = f"{crate}/{relative}"
            base = f"rust-api-{_slug(crate)}-{_slug(relative.removesuffix('.html'))}"
            key = base
            counter = 2
            while key in used_keys:
                key = f"{base}-{counter}"
                counter += 1
            used_keys.add(key)
            keys[source_relative] = key
            path = crate_dir / relative
            page_html = path.read_text(encoding="utf-8", errors="replace")
            entries.append((crate, relative, path, key, source_relative, page_html))

    pages: list[RustApiPage] = []
    for crate, relative, path, key, source_relative, page_html in entries:
        body = _rustdoc_body(page_html)
        if not body.strip():
            continue
        body = _rewrite_rustdoc_links(body, source_relative, key, keys)
        body = _prefix_ids(body, key)
        try:
            source = path.relative_to(root).as_posix()
        except ValueError:
            source = path.as_posix()
        pages.append(
            RustApiPage(
                key=key,
                title=_rustdoc_title(page_html, relative.removesuffix(".html")),
                group=f"Rust API reference ({crate})",
                source=source,
                body_html=body,
            )
        )
    return pages


collect_rust_api = collect_rust_pages


# Minimal print stylesheet for the standalone Rust API PDF. The combined PDF keeps
# its own cross-repository stylesheet in scripts/docs_pdf.py.
CSS = """
@page {
  size: A4;
  margin: 19mm 16mm 18mm 16mm;
  @top-left { content: \"Strength App documentation · \" string(group); color: #6b7280; font-size: 7.5pt; }
  @top-right { content: \"Rust API reference\"; color: #6b7280; font-size: 7.5pt; }
  @bottom-center { content: counter(page); color: #6b7280; font-size: 8pt; }
}
@page cover { margin: 0; @top-left { content: none; } @top-right { content: none; } @bottom-center { content: none; } }
html { font-size: 9.5pt; }
body { margin: 0; color: #1f2933; font-family: "DejaVu Sans", "Liberation Sans", sans-serif; line-height: 1.45; }
.cover { page: cover; height: 297mm; padding: 42mm 28mm 28mm; box-sizing: border-box; background: #123047; color: #f8fafc; }
.cover-kicker { color: #9cc3dd; font-size: 10pt; letter-spacing: 0.12em; text-transform: uppercase; }
.cover h1 { margin: 14mm 0 8mm; font-size: 28pt; line-height: 1.15; bookmark-level: none; }
.cover-copy { max-width: 125mm; font-size: 12pt; color: #d7e6f0; }
.cover-meta { margin-top: 35mm; font-size: 9pt; color: #9cc3dd; }
.toc { break-before: page; }
.toc h2 { font-size: 20pt; margin: 0 0 3mm; bookmark-level: 1; }
.toc-note { color: #6b7280; margin-bottom: 8mm; }
.toc-group { margin: 0 0 7mm; break-inside: avoid; }
.toc-repo { margin: 0 0 2mm; padding: 0 0 1.5mm; border-bottom: 1.5pt solid #123047; color: #123047; font-size: 12pt; bookmark-level: 2; }
.toc-repo { string-set: group content(); }
.toc-count { float: right; color: #6b7280; font-size: 8pt; font-weight: normal; }
.toc-list { margin: 0; padding: 0; list-style: none; }
.toc li { border-bottom: 0.5pt solid #d9dee5; padding: 2.2mm 0; }
.toc a { color: inherit; text-decoration: none; }
.toc-title { font-weight: bold; }
.toc-path { float: right; color: #6b7280; font-family: "DejaVu Sans Mono", monospace; font-size: 7.5pt; }
.toc-list a::after { content: target-counter(attr(href), page); float: right; margin-left: 4mm; color: #374151; }
.api-divider { break-before: page; padding: 12mm 0 6mm; border-bottom: 1.5pt solid #1f6f43; margin-bottom: 6mm; }
.api-divider h1 { font-size: 18pt; margin: 0 0 2mm; bookmark-level: 1; }
.api-divider p { color: #4b5563; margin: 0; }
.api-page { break-before: page; }
.api-page h1.api-title { font-size: 15pt; margin: 0 0 3mm; }
.api-page pre { font-size: 7.2pt; }
.api-page dl { margin: 2mm 0 3mm; }
.api-page dt { font-family: "DejaVu Sans Mono", monospace; font-size: 8pt; }
.api-page dd { margin: 0 0 1.5mm 5mm; }
.source { margin-bottom: 3mm; color: #6b7280; font-size: 7.5pt; }
.source-repo { display: inline-block; margin-right: 2mm; padding: 0.6mm 1.6mm; border-radius: 1pt; background: #e7f4ec; color: #1f6f43; font-family: "DejaVu Sans", sans-serif; font-weight: bold; }
.source-path { font-family: "DejaVu Sans Mono", monospace; }
h1, h2, h3, h4, h5, h6 { color: #123047; line-height: 1.25; bookmark-level: auto; }
h1 { font-size: 20pt; margin: 0 0 5mm; bookmark-level: 1; }
h2 { font-size: 14pt; margin: 7mm 0 3mm; bookmark-level: 2; }
h3 { font-size: 11.5pt; margin: 5mm 0 2mm; bookmark-level: 3; }
h4 { font-size: 10pt; margin: 4mm 0 1.5mm; bookmark-level: 4; }
p { margin: 0 0 2.4mm; }
ul, ol { margin: 0 0 2.8mm; padding-left: 6mm; }
li { margin: 0.5mm 0; }
blockquote { margin: 3mm 0; padding: 2mm 4mm; border-left: 2.5pt solid #9cc3dd; color: #374151; }
a { color: #155e91; text-decoration: none; }
code { font-family: "DejaVu Sans Mono", monospace; font-size: 8.2pt; background: #f1f5f9; padding: 0 0.6mm; border-radius: 1pt; }
pre { background: #f4f6f8; border: 0.5pt solid #d9dee5; border-radius: 2pt; padding: 2.5mm 3mm; white-space: pre-wrap; overflow-wrap: anywhere; font-size: 8pt; line-height: 1.35; margin: 2.5mm 0 3.5mm; }
pre code { background: none; padding: 0; font-size: 7.8pt; }
table { width: 100%; border-collapse: collapse; margin: 2.5mm 0 4mm; font-size: 7.8pt; line-height: 1.3; }
th, td { border: 0.5pt solid #c9d0d8; padding: 1.3mm 1.6mm; vertical-align: top; text-align: left; }
th { background: #eaf0f4; color: #123047; }
tr { break-inside: avoid; }
hr { border: none; border-top: 0.7pt solid #c9d0d8; margin: 5mm 0; }
img { max-width: 100%; }
"""


def collect_pages(
    root: Path = SERVER_ROOT,
    rustdoc_dir: Path | str | None = None,
    crates: tuple[str, ...] | list[str] | None = None,
) -> list[RustApiPage]:
    """Return the Rust API pages collected from rustdoc HTML below *root*."""
    return collect_rust_pages(root=root, rustdoc_dir=rustdoc_dir, crates=crates)


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    """Return the singular or plural label for *count*."""
    return singular if count == 1 else (plural or f"{singular}s")


def build_html(
    pages: tuple[RustApiPage, ...] | list[RustApiPage],
    title: str = DEFAULT_TITLE,
) -> str:
    """Build the self-contained HTML document for the Rust API pages."""
    grouped: dict[str, list[RustApiPage]] = {}
    for page in pages:
        grouped.setdefault(page.group, []).append(page)

    toc_groups: list[str] = []
    for group, group_pages in grouped.items():
        entries = "".join(
            f'<li><a href="#{page.section_id}">'
            f'<span class="toc-title">{html.escape(page.title)}</span>'
            f'<span class="toc-path">{html.escape(page.source)}</span></a></li>'
            for page in group_pages
        )
        toc_groups.append(
            f'<div class="toc-group">'
            f'<h3 class="toc-repo">{html.escape(group)}'
            f'<span class="toc-count">{len(group_pages)} {_plural(len(group_pages), "page")}</span></h3>'
            f'<ol class="toc-list">{entries}</ol></div>'
        )

    sections: list[str] = []
    for index, (group, group_pages) in enumerate(grouped.items(), start=1):
        sections.append(
            f'<section class="api-divider" id="api-group-{index}">'
            f'<h1>{html.escape(group)}</h1>'
            f'<p>Generated reference bundled from {len(group_pages)} '
            f'{_plural(len(group_pages), "page")} of the rendered documentation site.</p>'
            f"</section>"
        )
        for page in group_pages:
            sections.append(
                f'<section class="doc api-page" id="{page.section_id}">'
                f'<div class="source">'
                f'<span class="source-repo">{html.escape(page.group)}</span>'
                f'<span class="source-path">{html.escape(page.source)}</span>'
                f'</div><h1 class="api-title">{html.escape(page.title)}</h1>'
                f"{page.body_html}</section>"
            )

    cover = f"""
    <section class="cover">
      <div class="cover-kicker">API reference</div>
      <h1>{html.escape(title)}</h1>
      <p class="cover-copy">Generated reference rendered from rustdoc HTML.</p>
      <p class="cover-meta">{len(pages)} {_plural(len(pages), 'page')} across
      {len(grouped)} {_plural(len(grouped), 'crate')} · generated {date.today().isoformat()}</p>
    </section>
    """
    contents = f"""
    <section class="toc">
      <h2>Contents</h2>
      <p class="toc-note">Pages are grouped by crate.</p>
      {''.join(toc_groups)}
    </section>
    """
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{html.escape(title)}</title>
<style>{CSS}</style>
</head>
<body>
{cover}
{contents}
{''.join(sections)}
</body>
</html>
"""


def render_pdf(
    pages: tuple[RustApiPage, ...] | list[RustApiPage],
    output: Path = DEFAULT_OUTPUT,
    title: str = DEFAULT_TITLE,
    base_url: Path | None = None,
) -> int:
    """Render the Rust API pages to PDF and return its page count."""
    try:
        from weasyprint import HTML
    except (ImportError, OSError) as exc:  # pragma: no cover - optional dependency
        raise RuntimeError(
            "Rust PDF generation needs WeasyPrint and its native libraries; install "
            "the server docs extra (cd strength-training-app && .venv/bin/python -m "
            "pip install -e '.[docs]') or the portfolio's scripts/requirements-docs.txt"
        ) from exc
    output = Path(output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    if base_url is None:
        base_url = SERVER_ROOT
    document = HTML(
        string=build_html(pages, title), base_url=str(Path(base_url).resolve())
    ).render()
    document.write_pdf(str(output))
    return len(document.pages)


def print_list(pages: list[RustApiPage]) -> None:
    """Print the collected Rust API pages grouped by crate, for --list."""
    grouped: dict[str, list[RustApiPage]] = {}
    for page in pages:
        grouped.setdefault(page.group, []).append(page)
    for group, group_pages in grouped.items():
        print(f"== {group} - {len(group_pages)} {_plural(len(group_pages), 'page')} ==")
        for page in group_pages:
            print(f"  {page.source}\t{page.title}")
    print(
        f"{len(pages)} {_plural(len(pages), 'page')} across "
        f"{len(grouped)} {_plural(len(grouped), 'crate')}"
    )


def main(argv: list[str] | None = None) -> int:
    """Parse arguments, collect rustdoc pages and render the standalone PDF."""
    parser = argparse.ArgumentParser(
        prog="tools/rustdocs_pdf.py",
        description="Build one PDF from the generated Rust rustdoc HTML.",
        epilog=(
            "Examples:\n"
            "  python3 tools/rustdocs_pdf.py\n"
            "      Write dist/rustdocs.pdf from all rustdoc crates.\n"
            "  python3 tools/rustdocs_pdf.py --list\n"
            "      Print the included rustdoc pages without rendering.\n"
            "  python3 tools/rustdocs_pdf.py --crate resolver_core -o build/rust.pdf\n"
            "      Render one crate to a chosen path.\n"
            "  python3 tools/rustdocs_pdf.py --rustdoc-dir path/to/target/doc\n"
            "      Read rustdoc HTML from another output directory.\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=SERVER_ROOT,
        metavar="PATH",
        help="server or portfolio checkout root (default: server repository root)",
    )
    parser.add_argument(
        "--rustdoc-dir",
        type=Path,
        default=None,
        metavar="PATH",
        help="rustdoc output directory (default: <root>/rust/target/doc, or its strength-training-app parent)",
    )
    parser.add_argument(
        "--output",
        "-o",
        type=Path,
        default=None,
        metavar="PATH",
        help="PDF path (default: <root>/dist/rustdocs.pdf)",
    )
    parser.add_argument("--title", default=DEFAULT_TITLE, help="cover and PDF title")
    parser.add_argument(
        "--crate",
        action="append",
        dest="crates",
        metavar="NAME",
        help="include only this rustdoc crate directory; repeatable",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="print the included pages and exit",
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if args.rustdoc_dir is not None:
        rustdoc_dir = args.rustdoc_dir
        if not rustdoc_dir.is_absolute():
            rustdoc_dir = root / rustdoc_dir
    else:
        rustdoc_dir = None
    output = args.output if args.output is not None else root / "dist" / "rustdocs.pdf"
    try:
        pages = collect_pages(root=root, rustdoc_dir=rustdoc_dir, crates=args.crates)
        if args.list:
            print_list(pages)
            return 0
        if not pages:
            location = rustdoc_dir if rustdoc_dir is not None else _default_rustdoc_dir(root)
            raise RuntimeError(
                f"no rustdoc pages found below {location}; run "
                "'cargo doc --manifest-path rust/Cargo.toml --no-deps' first"
            )
        page_count = render_pdf(pages, output, args.title, base_url=root)
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    print(
        f"wrote {Path(output).resolve()} "
        f"({len(pages)} {_plural(len(pages), 'page')}, {page_count} PDF pages)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
