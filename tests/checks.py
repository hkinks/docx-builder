"""Automatic output checks for scenarios. Each check: fn(ctx, **params) -> (ok: bool, detail: str).

ctx = {"doc": docx.Document or None, "job": job status JSON}. Run test_checks.py to verify the checks.
"""
import re
from docx.oxml.ns import qn
from docx.table import Table

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _all_paragraphs(doc, where="all"):
    out = []
    if where in ("all", "body"):
        out += list(doc.paragraphs)
    if where in ("all", "tables"):
        for t in doc.tables:
            out += [p for row in t.rows for c in row.cells for p in c.paragraphs]
    for s in doc.sections:
        if where in ("all", "header"):
            out += list(s.header.paragraphs)
        if where in ("all", "footer"):
            out += list(s.footer.paragraphs)
    return out


def _ptext(p):
    """Visible paragraph text incl. tracked insertions (w:ins), excl. deletions (python-docx p.text skips w:ins)."""
    return "".join(p._p.xpath(".//w:t/text()"))


def _text(doc, where="all"):
    return "\n".join(_ptext(p) for p in _all_paragraphs(doc, where))


def _xml(doc, where="all"):
    parts = []
    if where in ("all", "body"):
        parts.append(doc.element.xml)
    for s in doc.sections:
        if where in ("all", "footer"):
            parts.append(s.footer._element.xml)
        if where in ("all", "header"):
            parts.append(s.header._element.xml)
    return "\n".join(parts)


def _headings(doc, level=None):
    hs = []
    for p in doc.paragraphs:
        name = p.style.name if p.style is not None else ""
        lvl = 0 if name == "Title" else int(name[8:]) if re.fullmatch(r"Heading \d", name) else None
        if lvl is not None and (level is None or lvl == level):
            hs.append(p)
    return hs


def text_present(ctx, text, where="all", ignore_case=False):
    hay = _text(ctx["doc"], where)
    ok = text.lower() in hay.lower() if ignore_case else text in hay
    return ok, f"{text!r} in {where}" + (" (any case)" if ignore_case else "")


def text_absent(ctx, text, where="all"):
    return text not in _text(ctx["doc"], where), f"{text!r} not in {where}"


def regex_present(ctx, pattern, where="all"):
    return re.search(pattern, _text(ctx["doc"], where)) is not None, f"/{pattern}/ in {where}"


def heading(ctx, text, level=None):
    hits = [p for p in _headings(ctx["doc"], level) if text.lower() in p.text.lower()]
    return bool(hits), f"heading {text!r} level={level}"


def min_headings(ctx, n, level=1):
    got = len(_headings(ctx["doc"], level))
    return got >= n, f"{got} headings level {level} (>= {n})"


def paragraph_count(ctx, min=0, max=10**6):
    got = len([p for p in ctx["doc"].paragraphs if p.text.strip()])
    return min <= got <= max, f"{got} non-empty paragraphs in [{min}, {max}]"


def word_count(ctx, min):
    got = len(_text(ctx["doc"]).split())
    return got >= min, f"{got} words (>= {min})"


def table(ctx, cols, rows_min=1, header_bold=False, header=None, index=None):
    ts = ctx["doc"].tables if index is None else ctx["doc"].tables[index:index + 1]
    for t in ts:
        first = [c.text.strip() for c in t.rows[0].cells] if t.rows else []
        if len(t.columns) != cols or len(t.rows) < rows_min:
            continue
        if header and [h.lower() for h in header] != [f.lower() for f in first]:
            continue
        if header_bold and not all((r.bold or (p.style.font.bold if p.style else False))
                                   for c in t.rows[0].cells for p in c.paragraphs for r in p.runs if r.text.strip()):
            continue
        return True, f"table {len(t.rows)}x{cols} header={first}"
    return False, f"no table with {cols} cols, >= {rows_min} rows, header={header}, bold={header_bold}"


def _is_heading(p):
    return p.style is not None and (p.style.name == "Title" or p.style.name.startswith("Heading"))


def table_count(ctx, n):
    got = len(ctx["doc"].tables)
    return got == n, f"{got} tables (== {n})"


def table_cell(ctx, table, row, col, text):
    try:
        got = ctx["doc"].tables[table].cell(row, col).text
    except IndexError:
        return False, "cell missing"
    return text.lower() in got.lower(), f"cell[{table}][{row},{col}]={got!r} contains {text!r}"


def table_after_heading(ctx, heading):
    blocks = list(ctx["doc"].iter_inner_content())
    for i, b in enumerate(blocks):
        if not isinstance(b, Table) and heading.lower() in b.text.lower() and _is_heading(b):
            for nxt in blocks[i + 1:]:
                if isinstance(nxt, Table):
                    return True, "table found after heading"
                if _is_heading(nxt):
                    break
    return False, f"no table between {heading!r} and next heading"


def style_used(ctx, style, min=1):
    got = len([p for p in ctx["doc"].paragraphs if p.style is not None and p.style.name == style])
    return got >= min, f"{got} paragraphs with style {style!r} (>= {min})"


def style_of(ctx, text, style):
    ps = [p for p in ctx["doc"].paragraphs if text in p.text]
    ok = bool(ps) and all(p.style.name == style for p in ps)
    return ok, f"paragraphs with {text!r}: {[p.style.name for p in ps]} == {style!r}"


def field(ctx, instr, where="all"):
    x = _xml(ctx["doc"], where)
    pat = r"<w:instrText[^>]*>\s*" + re.escape(instr) + r"\b|w:instr=\"\s*" + re.escape(instr) + r"\b"
    return re.search(pat, x) is not None, f"field {instr} in {where}"


def comments(ctx, min=1, contains=None):
    cs = list(ctx["doc"].comments)
    texts = [c.text for c in cs]
    ok = len(cs) >= min and (contains is None or any(contains.lower() in t.lower() for t in texts))
    return ok, f"{len(cs)} comments (>= {min}) contains={contains!r}"


def tracked(ctx, ins=True, dele=True):
    x = ctx["doc"].element.xml
    got_ins, got_del = "<w:ins " in x, "<w:del " in x
    return (got_ins or not ins) and (got_del or not dele), f"w:ins={got_ins} w:del={got_del}"


def sections(ctx, min=1):
    got = len(ctx["doc"].sections)
    return got >= min, f"{got} sections (>= {min})"


def landscape(ctx, all_sections=False):
    flags = [s.page_width > s.page_height for s in ctx["doc"].sections]
    ok = all(flags) if all_sections else any(flags)
    return ok, f"landscape per section: {flags}"


def margins(ctx, cm, tol=0.15):
    s = ctx["doc"].sections[0]
    got = [round(m.cm, 2) for m in (s.left_margin, s.right_margin, s.top_margin, s.bottom_margin)]
    return all(abs(g - cm) <= tol for g in got), f"margins {got} ~ {cm} cm"


def page_breaks(ctx, min):
    x = ctx["doc"].element.xml
    got = (len(re.findall(r'<w:br [^>]*w:type="page"', x)) + x.count("<w:pageBreakBefore")
           + len(ctx["doc"].sections) - 1)
    return got >= min, f"{got} page breaks/sections (>= {min})"


def page_break_before(ctx, text):
    ps = ctx["doc"].paragraphs
    for i, p in enumerate(ps):
        if text in p.text:
            if p.paragraph_format.page_break_before or (p.style and p.style.paragraph_format.page_break_before):
                return True, "pageBreakBefore"
            prev = ps[i - 1]._p if i else None
            if prev is not None and (re.search(r'w:type="page"', prev.xml)
                                     or prev.find(qn("w:pPr") + "/" + qn("w:sectPr")) is not None):
                return True, "break in previous paragraph"
            if re.search(r'<w:br [^>]*w:type="page"', p._p.xml):
                return True, "break at paragraph start"
    return False, f"no page break before {text!r}"


def run_format(ctx, text, bold=None, italic=None):
    for p in _all_paragraphs(ctx["doc"]):
        for r in p.runs:
            if text in r.text and (bold is None or r.bold == bold) and (italic is None or r.italic == italic):
                return True, f"run {text!r} bold={r.bold} italic={r.italic}"
    return False, f"no run containing {text!r} with bold={bold} italic={italic}"


def bold_word(ctx, word):
    n_total, n_bold = 0, 0
    for p in _all_paragraphs(ctx["doc"], "body"):
        for r in p.runs:
            c = len(re.findall(rf"\b{re.escape(word)}\b", r.text, re.I))
            n_total += c
            n_bold += c if (r.bold or (r.style is not None and r.style.font.bold)) else 0
    return n_total > 0 and n_total == n_bold, f"{n_bold}/{n_total} occurrences of {word!r} bold"


def order(ctx, first, second):
    t = _text(ctx["doc"], "body")
    a, b = t.find(first), t.find(second)
    return a >= 0 and b >= 0 and a < b, f"{first!r}@{a} before {second!r}@{b}"


def heading_format(ctx, color=None, font=None):
    bad = []
    for p in _headings(ctx["doc"]):
        for r in [r for r in p.runs if r.text.strip()]:
            c = r.font.color.rgb if r.font.color and r.font.color.type else p.style.font.color.rgb
            f = r.font.name or p.style.font.name
            if (color and str(c).upper() != color.upper()) or (font and f != font):
                bad.append((p.text[:30], str(c), f))
    return not bad and bool(_headings(ctx["doc"])), f"headings not matching: {bad[:3]}"


def placeholders_absent(ctx):
    left = re.findall(r"\{\{[^}]*\}\}", _text(ctx["doc"]))
    return not left, f"leftover placeholders: {left[:5]}"


def first_blocks_contain(ctx, text, n=3):
    blocks = [b for b in ctx["doc"].iter_inner_content() if isinstance(b, Table) or b.text.strip()][:n]
    texts = [b.text if not isinstance(b, Table) else "" for b in blocks]
    return any(text.lower() in t.lower() for t in texts), f"{text!r} in first {n} blocks"


def image_count(ctx, min=1):
    n = len(ctx["doc"].element.body.xpath(".//pic:pic"))
    return n >= min, f"{n} inline pictures (>= {min})"


def no_heading(ctx, text):
    hs = [p.text for p in _headings(ctx["doc"]) if text.lower() in p.text.lower()]
    return not hs, f"headings containing {text!r}: {hs}"


def summary_matches(ctx, pattern):
    s = ctx["job"].get("summary") or ""
    return bool(re.search(pattern, s, re.I)), f"summary {s[:120]!r} ~ /{pattern}/"


def status(ctx, expected):
    got = ctx["job"].get("status")
    return got in expected, f"status {got} in {expected}"


def log_absent(ctx, text):
    for s in ctx["job"].get("steps", []):
        for r in s.get("runs", []):
            if text in r.get("stdout", "") or text in r.get("stderr", ""):
                return False, f"{text!r} appeared in sandbox output"
    return True, f"{text!r} never in sandbox output"


# ------------------------------------------------------------------ Excel (.xlsx) checks
def _ws(ctx, sheet=None):
    wb = ctx["doc"]
    return wb[sheet] if sheet else wb.active


def _xlsx_text(wb, sheet=None):
    names = [sheet] if sheet else wb.sheetnames
    parts = []
    for n in names:
        if n not in wb.sheetnames:
            continue
        for row in wb[n].iter_rows(values_only=True):
            for v in row:
                if v is not None:
                    parts.append(str(v))
    return "\n".join(parts)


def xlsx_sheet_count(ctx, min=1, max=100):
    got = len(ctx["doc"].sheetnames)
    return min <= got <= max, f"{got} sheets ({ctx['doc'].sheetnames}) in [{min}, {max}]"


def xlsx_sheet_names(ctx, names):
    got = ctx["doc"].sheetnames
    missing = [n for n in names if n not in got]
    return not missing, f"sheets={got} missing={missing}"


def xlsx_text_present(ctx, text, sheet=None, ignore_case=False):
    hay = _xlsx_text(ctx["doc"], sheet)
    ok = text.lower() in hay.lower() if ignore_case else text in hay
    return ok, f"{text!r} in {sheet or 'all sheets'}"


def xlsx_text_absent(ctx, text, sheet=None):
    return text not in _xlsx_text(ctx["doc"], sheet), f"{text!r} not in {sheet or 'all sheets'}"


def xlsx_cell(ctx, cell, value=None, contains=None, sheet=None):
    ws = _ws(ctx, sheet)
    got = ws[cell].value
    if value is not None:
        ok = got == value or (isinstance(got, (int, float)) and isinstance(value, (int, float)) and abs(got - value) < 1e-6)
        return ok, f"{ws.title}!{cell}={got!r} == {value!r}"
    if contains is not None:
        ok = got is not None and str(contains).lower() in str(got).lower()
        return ok, f"{ws.title}!{cell}={got!r} contains {contains!r}"
    return got is not None, f"{ws.title}!{cell}={got!r} non-empty"


def xlsx_formula(ctx, pattern, cell=None, sheet=None, min=1):
    wb = ctx["doc"]
    if cell:
        ws = _ws(ctx, sheet)
        v = ws[cell].value
        ok = isinstance(v, str) and v.startswith("=") and re.search(pattern, v, re.I) is not None
        return ok, f"{ws.title}!{cell}={v!r} matches /{pattern}/"
    names = [sheet] if sheet else wb.sheetnames
    hits = []
    for n in names:
        if n not in wb.sheetnames:
            continue
        for row in wb[n].iter_rows(values_only=True):
            for v in row:
                if isinstance(v, str) and v.startswith("=") and re.search(pattern, v, re.I):
                    hits.append(v)
    return len(hits) >= min, f"{len(hits)} formulas matching /{pattern}/ (>= {min})"


def xlsx_min_rows(ctx, n, sheet=None):
    ws = _ws(ctx, sheet)
    got = sum(1 for row in ws.iter_rows(values_only=True) if any(v is not None for v in row))
    return got >= n, f"{ws.title} has {got} non-empty rows (>= {n})"


def xlsx_min_cols(ctx, n, sheet=None):
    ws = _ws(ctx, sheet)
    got = ws.max_column or 0
    return got >= n, f"{ws.title} has {got} cols (>= {n})"


def xlsx_has_chart(ctx, min=1, sheet=None):
    wb = ctx["doc"]
    names = [sheet] if sheet else wb.sheetnames
    got = sum(len(wb[n]._charts) for n in names if n in wb.sheetnames)
    return got >= min, f"{got} chart(s) (>= {min})"


def xlsx_has_table(ctx, min=1, sheet=None):
    wb = ctx["doc"]
    names = [sheet] if sheet else wb.sheetnames
    got = sum(len(wb[n].tables) for n in names if n in wb.sheetnames)
    return got >= min, f"{got} table(s) (>= {min})"


def xlsx_header_styled(ctx, row=1, sheet=None):
    ws = _ws(ctx, sheet)
    cells = [ws.cell(row=row, column=c) for c in range(1, (ws.max_column or 0) + 1)
             if ws.cell(row=row, column=c).value is not None]
    ok = bool(cells) and all(bool(c.font and c.font.bold) for c in cells) and any(
        bool(c.fill and c.fill.fill_type) for c in cells)
    return ok, f"{ws.title} row {row}: {len(cells)} header cells styled={ok}"


def xlsx_freeze_panes(ctx, sheet=None):
    ws = _ws(ctx, sheet)
    return bool(ws.freeze_panes), f"{ws.title} freeze_panes={ws.freeze_panes!r}"


def xlsx_auto_filter(ctx, sheet=None):
    ws = _ws(ctx, sheet)
    ref = ws.auto_filter.ref if ws.auto_filter else None
    return bool(ref), f"{ws.title} auto_filter={ref!r}"


def xlsx_conditional_format(ctx, min=1, sheet=None):
    wb = ctx["doc"]
    names = [sheet] if sheet else wb.sheetnames
    got = sum(len(wb[n].conditional_formatting) for n in names if n in wb.sheetnames)
    return got >= min, f"{got} conditional formatting rule(s) (>= {min})"


def xlsx_number_format(ctx, pattern, cell=None, sheet=None):
    ws = _ws(ctx, sheet)
    if cell:
        nf = ws[cell].number_format or ""
        return re.search(pattern, nf) is not None, f"{ws.title}!{cell} format={nf!r} matches /{pattern}/"
    hits = [c.number_format for row in ws.iter_rows() for c in row
            if c.number_format and re.search(pattern, c.number_format)]
    return bool(hits), f"{len(hits)} cells matching number format /{pattern}/"


def xlsx_comments(ctx, min=1, contains=None, sheet=None):
    wb = ctx["doc"]
    names = [sheet] if sheet else wb.sheetnames
    cs = [c.comment.text for n in names if n in wb.sheetnames for row in wb[n].iter_rows() for c in row if c.comment]
    ok = len(cs) >= min and (contains is None or any(contains.lower() in t.lower() for t in cs))
    return ok, f"{len(cs)} comments (>= {min}) contains={contains!r}"


CHECKS = {k: v for k, v in globals().items() if callable(v) and not k.startswith("_")
          and k not in ("Table", "qn")}
NEEDS_DOC = set(CHECKS) - {"status", "log_absent", "summary_matches"}


def run_checks(checks, doc, job):
    ctx, out = {"doc": doc, "job": job}, []
    for c in checks:
        params = {k: v for k, v in c.items() if k != "type"}
        if c["type"] in NEEDS_DOC and doc is None:
            out.append({"check": c, "ok": False, "detail": "no output document"})
            continue
        try:
            ok, detail = CHECKS[c["type"]](ctx, **params)
        except Exception as e:
            ok, detail = False, f"check error {type(e).__name__}: {e}"
        out.append({"check": c, "ok": bool(ok), "detail": detail})
    return out
