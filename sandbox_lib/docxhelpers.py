"""Helpers preloaded for sandboxed document code (python-docx 1.2.0 + lxml).

Import with `from docxhelpers import *`. Every helper is exercised by tests/test_checks.py.
"""
import datetime, itertools
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

__all__ = ["replace_text_preserving_runs", "replace_everywhere", "insert_paragraph_after",
           "delete_block", "set_cell_shading", "add_page_number_field", "add_toc", "add_comment",
           "set_table_borders", "find_paragraphs", "tracked_insert", "tracked_delete_run", "iter_blocks", "outline"]


def replace_text_preserving_runs(paragraph, old, new):
    """Replace `old` with `new` in one paragraph, even when `old` spans several runs.
    Formatting of the run where each match starts is kept. Returns the number of replacements."""
    count, search_from = 0, 0
    while True:
        runs = paragraph.runs
        full = "".join(r.text for r in runs)
        start = full.find(old, search_from)
        if not old or start < 0:
            return count
        end, pos, first = start + len(old), 0, True
        for r in runs:
            r_start, r_end = pos, pos + len(r.text)
            pos = r_end
            if r_end <= start or r_start >= end:
                continue
            keep_head = r.text[: max(0, start - r_start)]
            keep_tail = r.text[max(0, end - r_start):] if r_end > end else ""
            r.text = keep_head + (new if first else "") + keep_tail
            first = False
        count += 1
        search_from = start + len(new)


def _table_paragraphs(tables, seen_tc=None):
    seen_tc = set() if seen_tc is None else seen_tc
    paras = []
    for t in tables:
        for row in t.rows:
            for c in row.cells:
                if c._tc in seen_tc:
                    continue
                seen_tc.add(c._tc)
                paras += list(c.paragraphs)
                if c.tables:
                    paras += _table_paragraphs(c.tables, seen_tc)
    return paras


def replace_everywhere(doc, old, new):
    """replace_text_preserving_runs over body, tables (incl. nested), headers and footers. Returns the count."""
    paras = list(doc.paragraphs) + _table_paragraphs(doc.tables)
    for s in doc.sections:
        for part in (s.header, s.footer, s.first_page_header, s.first_page_footer,
                     s.even_page_header, s.even_page_footer):
            if not part.is_linked_to_previous:
                paras += list(part.paragraphs) + _table_paragraphs(part.tables)
    return sum(replace_text_preserving_runs(p, old, new) for p in paras)


def insert_paragraph_after(block, text="", style=None):
    """Insert a new paragraph directly after a paragraph or table; returns the new Paragraph."""
    new_p = OxmlElement("w:p")
    block._element.addnext(new_p)
    para = Paragraph(new_p, block._parent)
    if text:
        para.add_run(text)
    if style is not None:
        para.style = style
    return para


def delete_block(block):
    """Remove a paragraph or table from the document."""
    el = block._element
    el.getparent().remove(el)


def set_cell_shading(cell, fill_hex):
    """Background colour of a table cell, e.g. set_cell_shading(cell, 'D9E2F3')."""
    tcPr = cell._tc.get_or_add_tcPr()
    for old in tcPr.findall(qn("w:shd")):
        tcPr.remove(old)
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear"); shd.set(qn("w:color"), "auto"); shd.set(qn("w:fill"), fill_hex)
    tcPr.append(shd)


def set_table_borders(table, visible=True, size=4, color="auto"):
    """Show (single line, size in 1/8 pt) or hide all borders of a table, incl. inner lines."""
    tblPr = table._tbl.tblPr
    for old in tblPr.findall(qn("w:tblBorders")):
        tblPr.remove(old)
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        el = OxmlElement(f"w:{edge}")
        el.set(qn("w:val"), "single" if visible else "nil")
        if visible:
            el.set(qn("w:sz"), str(size)); el.set(qn("w:space"), "0"); el.set(qn("w:color"), color)
        borders.append(el)
    tblPr.append(borders)


def _field(paragraph, instr, placeholder):
    run = paragraph.add_run()
    for tag, attr in (("w:fldChar", "begin"), ("w:instrText", instr), ("w:fldChar", "separate")):
        el = OxmlElement(tag)
        if tag == "w:fldChar":
            el.set(qn("w:fldCharType"), attr)
        else:
            el.set(qn("xml:space"), "preserve"); el.text = attr
        run._r.append(el)
    run2 = paragraph.add_run(placeholder)
    end = OxmlElement("w:fldChar"); end.set(qn("w:fldCharType"), "end")
    run2._r.append(end)
    return run


def add_page_number_field(paragraph, with_total=False):
    """Append 'PAGE' (or 'PAGE of NUMPAGES') field, e.g. to section.footer.paragraphs[0]."""
    _field(paragraph, "PAGE", "1")
    if with_total:
        paragraph.add_run(" of ")
        _field(paragraph, "NUMPAGES", "1")


def add_toc(paragraph, levels="1-3"):
    """Turn an (empty) paragraph into a TOC field. Word fills it on open/update (F9)."""
    _field(paragraph, f'TOC \\o "{levels}" \\h \\z \\u', "Right-click and choose Update Field to build the table of contents.")


def add_comment(doc, runs, text, author="Agent", initials="AG"):
    """Anchor a comment on a Run or list of Runs (python-docx >= 1.2 native API)."""
    return doc.add_comment(runs, text=text, author=author, initials=initials)


def find_paragraphs(doc, contains=None, style=None):
    """Body paragraphs whose text contains `contains` and/or whose style name equals `style`."""
    return [p for p in doc.paragraphs
            if (contains is None or contains in p.text) and (style is None or p.style.name == style)]


_REV_ID = itertools.count(1000)


def _rev(tag, author):
    el = OxmlElement(tag)
    el.set(qn("w:id"), str(next(_REV_ID)))
    el.set(qn("w:author"), author)
    el.set(qn("w:date"), datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    return el


def tracked_insert(paragraph, text, author="Agent"):
    """Append `text` to a paragraph as a tracked insertion (w:ins), shown as a revision in Word."""
    ins = _rev("w:ins", author)
    r = OxmlElement("w:r"); t = OxmlElement("w:t")
    t.set(qn("xml:space"), "preserve"); t.text = text
    r.append(t); ins.append(r)
    paragraph._p.append(ins)
    return ins


def tracked_delete_run(run, author="Agent"):
    """Mark an existing run as a tracked deletion (w:del + w:delText)."""
    d = _rev("w:del", author)
    r = run._r
    r.addprevious(d); d.append(r)
    for t in r.findall(qn("w:t")):
        t.tag = qn("w:delText")
    return d


def iter_blocks(doc):
    """Paragraphs and tables of the body in document order."""
    return list(doc.iter_inner_content())


def outline(path, max_items=300, max_text=200):
    """Compact JSON-able description of a .docx (used by the server as model context)."""
    import docx
    doc = docx.Document(path)
    blocks = []
    for i, b in enumerate(doc.iter_inner_content()):
        if i >= max_items:
            blocks.append({"truncated": True}); break
        if isinstance(b, Table):
            first = [c.text[:40] for c in b.rows[0].cells] if b.rows else []
            blocks.append({"i": i, "table": f"{len(b.rows)}x{len(b.columns)}",
                           "style": b.style.name if b.style else None, "first_row": first})
        else:
            blocks.append({"i": i, "style": b.style.name, "text": b.text[:max_text]})
    sec = doc.sections[0]
    return {
        "blocks": blocks,
        "sections": len(doc.sections),
        "orientation": str(sec.orientation), "page_width_cm": round(sec.page_width.cm, 1) if sec.page_width else None,
        "header": [p.text[:max_text] for p in sec.header.paragraphs if p.text],
        "footer": [p.text[:max_text] for p in sec.footer.paragraphs if p.text],
        "comments": len(list(doc.comments)),
        "paragraph_styles_in_doc": sorted({p.style.name for p in doc.paragraphs}),
    }
