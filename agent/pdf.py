"""Renders a Markdown resume to PDF with Playwright Chromium.

Templates:
  executive_two_page  serif name, accent rule, headline figures; up to two Letter pages (default)
  executive_one_page  same look, fitted to one page (consulting firms)
  jakes               Jake's Resume style, fitted to one page
The renderer shrinks the type in small steps until the page budget is met, and never goes below 10.5px."""
from __future__ import annotations

import re
from pathlib import Path

import markdown
from jinja2 import Environment, FileSystemLoader, select_autoescape

TEMPLATES = Path(__file__).parent / "templates"
PAGE_BUDGET = {"executive_two_page": 2, "executive_one_page": 1, "jakes": 1}
_env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape(["html"]))


def split_header(md: str) -> tuple[str, str, str, str]:
    lines = md.strip().splitlines()
    name = lines[0].lstrip("# ").strip() if lines else ""
    rest = lines[1:]
    head = []
    while rest and not rest[0].startswith("#"):
        if rest[0].strip():
            head.append(rest[0].strip())
        rest = rest[1:]
    headline = head[0].strip("*_ ") if head else ""
    contact = head[1] if len(head) > 1 else ""
    return name, headline, contact, "\n".join(rest)


def _rows(html: str) -> str:
    """Turns 'Left part · Right part' lines into left and right aligned rows (dates, locations)."""
    def fix(m: re.Match) -> str:
        tag, inner = m.group(1), m.group(2)
        parts = inner.rsplit(" · ", 1)
        # Only company and role lines ("**Company** · City", "**Title** · dates") become rows.
        if len(parts) != 2 or len(re.sub("<[^>]+>", "", parts[1])) > 40:
            return m.group(0)
        if tag != "h3" and not parts[0].lstrip().startswith("<strong>"):
            return m.group(0)
        cls = "role" if re.search(r"\d", parts[1]) else "company"
        return f'<div class="row {cls}"><span>{parts[0]}</span><span class="right">{parts[1]}</span></div>'
    return re.sub(r"<(h3|p)>(.*?)</\1>", fix, html)


def normalize_md(body_md: str) -> str:
    """Python Markdown only starts a list after a blank line, so a bullet list right under a role line or a
    "Client:" line used to collapse into one long paragraph. Give role lines their own paragraph and make sure
    every list starts on a fresh block."""
    lines: list[str] = []
    for raw in body_md.splitlines():
        line = raw.rstrip()
        is_bullet = bool(re.match(r"^\s*[-*•]\s+", line))
        if is_bullet:
            line = re.sub(r"^\s*[*•]\s+", "- ", line)
        if line.startswith("**"):
            lines.extend(["", line, ""])
            continue
        if is_bullet and lines and lines[-1].strip() and not re.match(r"^\s*-\s+", lines[-1]):
            lines.append("")
        lines.append(line)
    return "\n".join(lines)


def to_html(body_md: str) -> str:
    html = _rows(markdown.markdown(normalize_md(body_md)))
    html = re.sub(r"<p>(Clients?:[^<]*)</p>", r'<p class="client">\1</p>', html)
    # Certifications are kept in full, so set them in two columns to save space.
    html = re.sub(r"(<h2>Certifications(?: (?:&amp;|&) Courses)?</h2>\s*)<ul>", r'\1<ul class="two-col">', html)
    # Skills rows ("**Category:** a • b • c") become a two column grid: category on the left, items on the right.
    def skills(m: re.Match) -> str:
        rows = re.sub(r"<p><strong>([^<]+?):?</strong>:?\s*(.*?)</p>",
                      r'<div class="skill"><b>\1</b><span>\2</span></div>', m.group(2), flags=re.S)
        return m.group(1) + rows
    html = re.sub(r"(<h2>Skills</h2>)(.*?)(?=<h2>|$)", skills, html, flags=re.S)
    return html


def _md_body(body_md: str) -> str:
    return to_html(body_md)


def page_count(pdf: bytes) -> int:
    return len(re.findall(rb"/Type\s*/Page[^s]", pdf))


def html_for(md: str, template: str = "executive_two_page", highlights: list | None = None,
             accent: str = "#1f3a5f", size: float | None = None) -> str:
    """The exact HTML the PDF is printed from (used for the live preview on the review page)."""
    name, headline, contact, body_md = split_header(md)
    return _env.get_template("resume.html.j2").render(
        template=template, name=name, headline=headline, contact=contact, body=_md_body(body_md),
        highlights=highlights or [], accent=accent, base_px=size or (12.5 if template != "jakes" else 12.0),
        margin="0.55in 0.62in" if template.startswith("executive") else "0.45in 0.5in",
        line_height=1.32 if template.startswith("executive") else 1.2)


def render(md: str, out_path: Path, template: str = "executive_two_page", highlights: list | None = None,
           accent: str = "#1f3a5f") -> int:
    from playwright.sync_api import sync_playwright

    name, headline, contact, body_md = split_header(md)
    body = _md_body(body_md)
    budget = PAGE_BUDGET.get(template, 2)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page()
            size, pages, data = 12.5 if template != "jakes" else 12.0, 0, b""
            while True:
                html = _env.get_template("resume.html.j2").render(
                    template=template, name=name, headline=headline, contact=contact, body=body,
                    highlights=highlights or [], accent=accent, base_px=size,
                    margin="0.55in 0.62in" if template.startswith("executive") else "0.45in 0.5in",
                    line_height=1.32 if template.startswith("executive") else 1.2)
                page.set_content(html, wait_until="networkidle")
                opts = {"format": "Letter", "print_background": True}
                if budget > 1:
                    opts.update(display_header_footer=True, header_template="<span></span>",
                                footer_template=f'<div style="font-size:8px;width:100%;text-align:right;'
                                                f'padding-right:0.62in;color:#4a5160">{name} · page '
                                                f'<span class="pageNumber"></span> of <span class="totalPages"></span></div>',
                                margin={"top": "0.55in", "bottom": "0.6in", "left": "0.62in", "right": "0.62in"})
                data = page.pdf(**opts)
                pages = page_count(data)
                if pages <= budget or size <= 10.5:
                    break
                size -= 0.5
        finally:
            browser.close()
    out_path.write_bytes(data)
    return pages


def pick_template(company: str, cfg: dict) -> str:
    consult = [c.lower() for c in cfg["pdf"]["consulting_employers"]]
    return cfg["pdf"]["consulting_template"] if company.lower() in consult else cfg["pdf"]["default_template"]
