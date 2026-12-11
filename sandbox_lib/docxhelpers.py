"""Helpers preloaded for sandboxed document code (python-docx 1.2.0 + lxml).

Import with `from docxhelpers import *`. Every helper is exercised by tests/test_checks.py.
"""
import copy, datetime, io, itertools, re
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

__all__ = ["replace_text_preserving_runs", "replace_everywhere", "insert_paragraph_after",
           "delete_block", "set_cell_shading", "add_page_number_field", "add_toc", "add_comment",
           "set_table_borders", "find_paragraphs", "tracked_insert", "tracked_delete_run", "iter_blocks", "outline",
           "section_blocks", "blocks_between", "import_blocks", "append_document"]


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


def _find_block(doc, ref, start=0):
    """Resolve ref (block object, or text prefix/substring of a paragraph) to an index in iter_blocks(doc)."""
    blocks = iter_blocks(doc)
    for i, b in enumerate(blocks):
        if i < start:
            continue
        if ref is b or (not isinstance(ref, str) and getattr(ref, "_element", None) is b._element):
            return i, blocks
        if isinstance(ref, str) and isinstance(b, Paragraph) and ref.strip().lower() in b.text.strip().lower():
            return i, blocks
    raise ValueError(f"block not found: {ref!r}")


def _heading_level(p):
    name = p.style.name if p.style is not None else ""
    if name == "Title":
        return 0
    m = re.fullmatch(r"Heading (\d)", name)
    return int(m.group(1)) if m else None


def section_blocks(doc, heading, include_heading=True):
    """Blocks of the section that starts at the paragraph whose text equals/contains `heading` (a Heading or Title
    paragraph is preferred) and runs until the next heading of the same or higher level (or the end).
    Raises ValueError when the heading does not exist, so a missing section can be reported instead of invented."""
    blocks = iter_blocks(doc)
    want = heading.strip().lower() if isinstance(heading, str) else None
    cand = [i for i, b in enumerate(blocks) if isinstance(b, Paragraph) and _heading_level(b) is not None
            and (b.text.strip().lower() == want if want else b._element is heading._element)]
    if not cand and want:
        cand = [i for i, b in enumerate(blocks) if isinstance(b, Paragraph) and _heading_level(b) is not None
                and want in b.text.strip().lower()]
    if not cand:
        raise ValueError(f"no heading {heading!r} in document")
    i = cand[0]
    level, end = _heading_level(blocks[i]), len(blocks)
    for j in range(i + 1, len(blocks)):
        lv = _heading_level(blocks[j]) if isinstance(blocks[j], Paragraph) else None
        if lv is not None and lv <= level:
            end = j
            break
    return blocks[(i if include_heading else i + 1):end]


def blocks_between(doc, first, last, inclusive=True):
    """Blocks from `first` to `last` (block objects or paragraph text snippets), e.g. 'insert paragraphs X..Y'."""
    i, blocks = _find_block(doc, first)
    j, _ = _find_block(doc, last, start=i)
    return blocks[(i if inclusive else i + 1):(j + 1 if inclusive else j)]


_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


def _copy_style(src_doc, dest_doc, style_id, seen):
    if not style_id or style_id in seen:
        return
    seen.add(style_id)
    src_styles = src_doc.styles.element
    dest_styles = dest_doc.styles.element
    if any(st.get(qn("w:styleId")) == style_id for st in dest_styles.findall(qn("w:style"))):
        return
    for st in src_styles.findall(qn("w:style")):
        if st.get(qn("w:styleId")) == style_id:
            for ref in ("w:basedOn", "w:link", "w:next"):
                el = st.find(qn(ref))
                if el is not None:
                    _copy_style(src_doc, dest_doc, el.get(qn("w:val")), seen)
            dest_styles.append(copy.deepcopy(st))
            return


def _copy_numbering(src_doc, dest_doc, num_id, cache):
    """Copy a list definition (num + abstractNum) from src to dest numbering part; returns the new numId."""
    if num_id in cache:
        return cache[num_id]
    try:
        src_num = src_doc.part.numbering_part.element
        dest_num = dest_doc.part.numbering_part.element
    except Exception:
        return num_id
    num = next((n for n in src_num.findall(qn("w:num")) if n.get(qn("w:numId")) == str(num_id)), None)
    if num is None:
        return num_id
    abs_id = num.find(qn("w:abstractNumId")).get(qn("w:val"))
    absn = next((a for a in src_num.findall(qn("w:abstractNum")) if a.get(qn("w:abstractNumId")) == abs_id), None)
    ids = [int(n.get(qn("w:numId"))) for n in dest_num.findall(qn("w:num"))]
    abs_ids = [int(a.get(qn("w:abstractNumId"))) for a in dest_num.findall(qn("w:abstractNum"))]
    new_num_id, new_abs_id = max(ids + [0]) + 1, max(abs_ids + [0]) + 1
    if absn is not None:
        a2 = copy.deepcopy(absn)
        a2.set(qn("w:abstractNumId"), str(new_abs_id))
        for tag in ("w:nsid", "w:tmpl"):
            for e in a2.findall(qn(tag)):
                a2.remove(e)
        first_num = dest_num.find(qn("w:num"))        # abstractNum elements must precede num elements
        (first_num.addprevious(a2) if first_num is not None else dest_num.append(a2))
    n2 = copy.deepcopy(num)
    n2.set(qn("w:numId"), str(new_num_id))
    n2.find(qn("w:abstractNumId")).set(qn("w:val"), str(new_abs_id))
    dest_num.append(n2)
    cache[num_id] = new_num_id
    return new_num_id


def _strip_unportable(el):
    """Section breaks, bookmarks and comment anchors would dangle in the destination: drop them."""
    for tag in ("w:sectPr", "w:bookmarkStart", "w:bookmarkEnd", "w:commentRangeStart", "w:commentRangeEnd"):
        for e in list(el.iter(qn(tag))):
            if e is not el and e.getparent() is not None:
                e.getparent().remove(e)
    for e in list(el.iter(qn("w:commentReference"))):
        run = e.getparent()
        run.getparent().remove(run)


def _copy_dependencies(el, src_doc, dest_doc, seen_styles, num_cache):
    for tag in ("w:pStyle", "w:rStyle", "w:tblStyle"):
        for e in el.iter(qn(tag)):
            _copy_style(src_doc, dest_doc, e.get(qn("w:val")), seen_styles)
    for e in el.iter(qn("w:numId")):
        e.set(qn("w:val"), str(_copy_numbering(src_doc, dest_doc, e.get(qn("w:val")), num_cache)))


def _relate(src_doc, dest_doc, rid):
    """New relationship id in dest for src relationship rid, or None when it cannot be carried over."""
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    rel = src_doc.part.rels.get(rid)
    if rel is None:
        return None
    if rel.is_external:
        return dest_doc.part.relate_to(rel.target_ref, rel.reltype, is_external=True)
    if rel.reltype == RT.IMAGE:
        return dest_doc.part.get_or_add_image(io.BytesIO(rel.target_part.blob))[0]
    return None  # unsupported relationship (chart, OLE ...)


def _relink(el, src_doc, dest_doc, rel_cache):
    for e in list(el.iter()):
        for attr in (_R + "embed", _R + "link", _R + "id"):
            rid = e.get(attr)
            if rid is None:
                continue
            if rid not in rel_cache:
                rel_cache[rid] = _relate(src_doc, dest_doc, rid)
            if rel_cache[rid] is not None:
                e.set(attr, rel_cache[rid])
            elif e.getparent() is not None:
                e.getparent().remove(e)


def _renumber_drawings(el, doc_pr_ids):
    for e in el.iter("{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}docPr"):
        doc_pr_ids.append(max(doc_pr_ids) + 1)
        e.set("id", str(doc_pr_ids[-1]))


def import_blocks(dest_doc, src_doc, blocks, after=None):
    """Copy body blocks (paragraphs/tables of `src_doc`, e.g. from section_blocks/blocks_between/iter_blocks) into
    `dest_doc`, after the block `after` (default: end of the body, before the final section properties).
    Keeps formatting and brings along what the blocks depend on: styles (and their base styles), list numbering,
    images and hyperlinks (re-linked to the destination package). Comments, bookmarks and section breaks inside the
    copied blocks are dropped. Returns the new blocks (Paragraph/Table) in order."""
    from docx.table import Table
    seen_styles, num_cache, rel_cache, new_blocks = set(), {}, {}, []
    body = dest_doc.element.body
    anchor = after._element if after is not None else None
    doc_pr_ids = [int(x) for x in dest_doc.element.xpath("//wp:docPr/@id")] or [0]
    for blk in blocks:
        el = copy.deepcopy(blk._element if hasattr(blk, "_element") else blk)
        _strip_unportable(el)
        _copy_dependencies(el, src_doc, dest_doc, seen_styles, num_cache)
        _relink(el, src_doc, dest_doc, rel_cache)
        _renumber_drawings(el, doc_pr_ids)
        if anchor is not None:
            anchor.addnext(el)
        elif body.sectPr is not None:
            body.sectPr.addprevious(el)
        else:
            body.append(el)
        anchor = el
        new_blocks.append(Table(el, dest_doc._body) if el.tag == qn("w:tbl") else Paragraph(el, dest_doc._body))
    return new_blocks


def append_document(dest_doc, src_doc, heading=None, level=1, page_break=True):
    """Append the whole body of `src_doc` to the end of `dest_doc` (via import_blocks). With `heading`, a heading
    paragraph of that text/level is added first, and with page_break=True it starts on a new page
    (page_break_before on the heading, or a page break paragraph when there is no heading)."""
    first = None
    if heading:
        h = dest_doc.add_heading(heading, level=level)
        h.paragraph_format.page_break_before = bool(page_break)
        first = h
    elif page_break:
        dest_doc.add_page_break()
    new = import_blocks(dest_doc, src_doc, iter_blocks(src_doc))
    return ([first] if first is not None else []) + new


def fit_outline(result, key, max_bytes):
    """Drop entries from the end of result[key] until the JSON (ensure_ascii) fits max_bytes; count them."""
    import json
    items = result[key]
    while max_bytes and items and len(json.dumps(result, ensure_ascii=True)) > max_bytes:
        drop = max(1, len(items) // 4)
        del items[-drop:]
        result["omitted_" + key] = result.get("omitted_" + key, 0) + drop
    return result


def outline(path, max_items=300, max_text=200, max_bytes=None):
    """Compact JSON-able description of a .docx (used by the server as model context).
    max_bytes: shrink to fit (blocks are dropped from the end and counted in omitted_blocks)."""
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
    result = {
        "blocks": blocks,
        "sections": len(doc.sections),
        "orientation": str(sec.orientation), "page_width_cm": round(sec.page_width.cm, 1) if sec.page_width else None,
        "header": [p.text[:max_text] for p in sec.header.paragraphs if p.text],
        "footer": [p.text[:max_text] for p in sec.footer.paragraphs if p.text],
        "comments": len(list(doc.comments)),
        "paragraph_styles_in_doc": sorted({p.style.name for p in doc.paragraphs})[:50],
    }
    return fit_outline(result, "blocks", max_bytes)
