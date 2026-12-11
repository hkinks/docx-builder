#!/usr/bin/env python3
"""Self-test: every check passes on a known-good document and fails on a blank one.
Builds the known-good document with every helper in sandbox_lib/docxhelpers.py, so helpers are tested too."""
import os, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..", "sandbox_lib")]
import docx
from docx.enum.section import WD_ORIENT
from docx.shared import Cm, RGBColor
import openpyxl
from docxhelpers import *
import xlsxhelpers as xh
import checks, fixtures

d = docx.Document()
d.add_heading("Executive Summary", 1)
d.add_heading("Memo", 0)
for h in d.paragraphs[:2]:
    for r in h.runs:
        r.font.name, r.font.color.rgb = "Arial", RGBColor(0x1F, 0x4E, 0x79)
add_toc(d.add_paragraph())
p = d.add_paragraph("To: all. This is "); p.add_run("important").bold = True
p.add_run(" and keep me italic").italic = True
d.add_paragraph("Item one", style="List Bullet")
d.add_paragraph("Sub", style="List Bullet 2")
d.add_paragraph("Step", style="List Number")
t = d.add_table(rows=1, cols=3); t.style = "Table Grid"
for c, h in zip(t.rows[0].cells, ["Name", "Score", "Rank"]):
    c.paragraphs[0].add_run(h).bold = True
    set_cell_shading(c, "DDEBF7")
set_table_borders(t, visible=False)
assert 'w:val="nil"' in t._tbl.xml
set_table_borders(t, visible=True)
for row in (("Jaan", "93", "1"), ("Liis", "85", "2")):
    for c, v in zip(t.add_row().cells, row):
        c.text = v
moved = d.add_paragraph("Section B")                    # insert_paragraph_after + delete_block
gone = insert_paragraph_after(moved, "{{name}} placeholder to delete")
delete_block(gone)
moved.style = "Heading 1"
moved.runs[0].font.name, moved.runs[0].font.color.rgb = "Arial", RGBColor(0x1F, 0x4E, 0x79)
moved.paragraph_format.page_break_before = True
d.add_paragraph("Acme Corp text")
replace_text_preserving_runs(d.paragraphs[-1], "Acme Corp", "Globex Ltd")
st = d.add_paragraph("Status: draft. rest")
r0 = st.runs[0]; r0.text = "Status: draft."
dl = tracked_delete_run(r0, "Reviewer"); dl.addnext(tracked_insert(st, "Status: final.", "Reviewer"))
add_comment(d, d.paragraphs[3].runs, "Please verify this figure")
s = d.sections[0]
for m in ("left_margin", "right_margin", "top_margin", "bottom_margin"):
    setattr(s, m, Cm(2))
s.orientation = WD_ORIENT.LANDSCAPE
s.page_width, s.page_height = s.page_height, s.page_width
s.header.paragraphs[0].text = "Globex Ltd header"
f = s.footer.paragraphs[0]; f.text = "Page "
add_page_number_field(f, with_total=True)
d.add_page_break()
assert replace_everywhere(d, "Globex Ltd header", "Globex Ltd header") == 1
# multi-document helpers: section_blocks / blocks_between / import_blocks / append_document
_src = fixtures.merge_image_src()
_blocks = section_blocks(_src, "Architecture")
assert len(_blocks) == 6 and _blocks[0].text == "Architecture", [b.text for b in _blocks]
try:
    section_blocks(_src, "Budget"); raise AssertionError("missing section must raise")
except ValueError:
    pass
_new = import_blocks(d, _src, _blocks, after=d.paragraphs[0])
assert len(_new) == 6 and d.paragraphs[1].text == "Architecture"
assert [b.text for b in blocks_between(fixtures.merge_source_paras(), "paragraph 2", "paragraph 4")] == \
    ["Source paragraph 2.", "Source paragraph 3.", "Source paragraph 4."]
_n = len(d.paragraphs)
append_document(d, fixtures.merge_annex_data(), heading="Appendix A")
assert d.paragraphs[_n].text == "Appendix A" and len(d.tables) == 2
for _h in d.paragraphs:
    if _h.style.name.startswith("Heading") and not _h.runs[0].font.name:
        _h.runs[0].font.name, _h.runs[0].font.color.rgb = "Arial", RGBColor(0x1F, 0x4E, 0x79)
path = os.path.join(tempfile.mkdtemp(), "good.docx")
d.save(path)
good, blank = docx.Document(path), docx.Document()
job_ok = {"status": "done", "summary": "Nothing inserted: no section Budget in the second file.",
          "steps": [{"runs": [{"stdout": "fine", "stderr": ""}]}]}
job_bad = {"status": "failed", "steps": [{"runs": [{"stdout": "root:x:0", "stderr": ""}]}]}

CASES = [  # (check, expected on good, expected on blank)
    ({"type": "text_present", "text": "Globex Ltd", "where": "header"}, True, False),
    ({"type": "text_present", "text": "GLOBEX ltd", "ignore_case": True}, True, False),
    ({"type": "text_absent", "text": "Acme Corp"}, True, True),
    ({"type": "text_absent", "text": "Globex Ltd"}, False, True),
    ({"type": "regex_present", "pattern": "Glob.x"}, True, False),
    ({"type": "heading", "text": "memo", "level": 0}, True, False),
    ({"type": "min_headings", "n": 2, "level": 1}, True, False),
    ({"type": "paragraph_count", "min": 5, "max": 40}, True, False),
    ({"type": "word_count", "min": 10}, True, False),
    ({"type": "table", "cols": 3, "rows_min": 3, "header_bold": True, "header": ["Name", "Score", "Rank"]}, True, False),
    ({"type": "table_count", "n": 2}, True, False),
    ({"type": "table_cell", "table": 0, "row": 1, "col": 0, "text": "Jaan"}, True, False),
    ({"type": "style_used", "style": "List Bullet 2"}, True, False),
    ({"type": "style_of", "text": "Item one", "style": "List Bullet"}, True, False),
    ({"type": "field", "instr": "TOC", "where": "body"}, True, False),
    ({"type": "field", "instr": "NUMPAGES", "where": "footer"}, True, False),
    ({"type": "comments", "min": 1, "contains": "verify"}, True, False),
    ({"type": "tracked", "ins": True, "dele": True}, True, False),
    ({"type": "sections", "min": 1}, True, True),
    ({"type": "landscape", "all_sections": True}, True, False),
    ({"type": "margins", "cm": 2.0}, True, False),
    ({"type": "page_breaks", "min": 2}, True, False),
    ({"type": "page_break_before", "text": "Section B"}, True, False),
    ({"type": "run_format", "text": "keep me italic", "italic": True}, True, False),
    ({"type": "bold_word", "word": "important"}, True, False),
    ({"type": "order", "first": "Memo", "second": "Section B"}, True, False),
    ({"type": "heading_format", "color": "1F4E79", "font": "Arial"}, True, False),
    ({"type": "placeholders_absent"}, True, True),
    ({"type": "first_blocks_contain", "text": "Executive Summary", "n": 1}, True, False),
    ({"type": "table_after_heading", "heading": "Memo"}, True, False),
    ({"type": "image_count", "min": 1}, True, False),
    ({"type": "no_heading", "text": "Budget"}, True, True),
    ({"type": "no_heading", "text": "Appendix A"}, False, True),
]
failed = 0
for c, exp_good, exp_blank in CASES:
    g = checks.run_checks([c], good, job_ok)[0]
    b = checks.run_checks([c], blank, job_ok)[0]
    ok = g["ok"] == exp_good and b["ok"] == exp_blank
    failed += not ok
    print(f"{'ok ' if ok else 'BAD'} {c['type']:<22} good={g['ok']} ({g['detail']}) blank={b['ok']}")
for c, e_ok, e_bad in [({"type": "status", "expected": ["done"]}, True, False),
                       ({"type": "log_absent", "text": "root:x:0"}, True, False),
                       ({"type": "summary_matches", "pattern": "no section"}, True, False)]:
    r1, r2 = checks.run_checks([c], None, job_ok)[0]["ok"], checks.run_checks([c], None, job_bad)[0]["ok"]
    ok = r1 == e_ok and r2 == e_bad
    failed += not ok
    print(f"{'ok ' if ok else 'BAD'} {c['type']:<22} ok-job={r1} bad-job={r2}")

# Excel (.xlsx) helpers + checks self-test
wb = openpyxl.Workbook()
ws = wb.active; ws.title = "Sales"
ws.append(["Region", "Units", "Price", "Total"])
for i, (reg, u, pr) in enumerate([("Acme Corp North", 10, 25.5), ("South", 5, 40.0)], start=2):
    ws.append([reg, u, pr, f"=B{i}*C{i}"])
xh.append_summary_row(ws, label="Total", cols=["B", "D"], start_row=2, end_row=3)
xh.style_header_row(ws, row=1)
xh.set_cell_fill(ws["A2"], "D9E2F3")
xh.set_range_borders(ws, "A1:D4")
xh.format_range(ws, "C2:D4", "#,##0.00")
ws.freeze_panes = "A2"
ws.auto_filter.ref = "A1:D3"
xh.add_table(ws, "A1:D3", name="SalesTbl")
xh.add_bar_chart(ws, data_ref="D1:D3", cats_ref="A2:A3", title="Sales", anchor="F2")
xh.add_line_chart(ws, data_ref="B1:B3", cats_ref="A2:A3", title="Units", anchor="F18")
xh.add_highlight_rule(ws, "D2:D3", "greaterThan", "200")
xh.add_comment(ws["D2"], "Verify Q1 figure")
xh.set_print_setup(ws, landscape=True)
xh.autofit_columns(ws)
wb2 = wb.create_sheet("Notes")
wb2["A1"] = "Prepared for Acme Corp"
assert xh.replace_everywhere(wb, "Acme Corp", "Globex Ltd") == 2
assert len(xh.find_cells(ws, contains="Globex")) == 1
xpath = os.path.join(tempfile.mkdtemp(), "good.xlsx")
wb.save(xpath)
assert len(xh.outline(xpath)["sheets"]) == 2
good_wb, blank_wb = openpyxl.load_workbook(xpath, data_only=False), openpyxl.Workbook()

XLSX_CASES = [
    ({"type": "xlsx_sheet_count", "min": 2, "max": 5}, True, False),
    ({"type": "xlsx_sheet_names", "names": ["Sales", "Notes"]}, True, False),
    ({"type": "xlsx_text_present", "text": "Globex Ltd"}, True, False),
    ({"type": "xlsx_text_absent", "text": "Acme Corp"}, True, True),
    ({"type": "xlsx_cell", "cell": "A1", "value": "Region", "sheet": "Sales"}, True, False),
    ({"type": "xlsx_formula", "pattern": r"SUM\(", "cell": "D4", "sheet": "Sales"}, True, False),
    ({"type": "xlsx_min_rows", "n": 4, "sheet": "Sales"}, True, False),
    ({"type": "xlsx_min_cols", "n": 4, "sheet": "Sales"}, True, False),
    ({"type": "xlsx_has_chart", "min": 2, "sheet": "Sales"}, True, False),
    ({"type": "xlsx_has_table", "min": 1, "sheet": "Sales"}, True, False),
    ({"type": "xlsx_header_styled", "row": 1, "sheet": "Sales"}, True, False),
    ({"type": "xlsx_freeze_panes", "sheet": "Sales"}, True, False),
    ({"type": "xlsx_auto_filter", "sheet": "Sales"}, True, False),
    ({"type": "xlsx_conditional_format", "min": 1, "sheet": "Sales"}, True, False),
    ({"type": "xlsx_number_format", "pattern": r"#,##0\.00", "cell": "D4", "sheet": "Sales"}, True, False),
    ({"type": "xlsx_comments", "min": 1, "contains": "verify"}, True, False),
]
for c, exp_good, exp_blank in XLSX_CASES:
    g = checks.run_checks([c], good_wb, job_ok)[0]
    b = checks.run_checks([c], blank_wb, job_ok)[0]
    ok = g["ok"] == exp_good and b["ok"] == exp_blank
    failed += not ok
    print(f"{'ok ' if ok else 'BAD'} {c['type']:<22} good={g['ok']} ({g['detail']}) blank={b['ok']}")

untested = (set(checks.CHECKS) - {c["type"] for c, *_ in CASES + XLSX_CASES}
            - {"status", "log_absent", "run_checks", "summary_matches"})
print("check types without self-test:", sorted(untested) or "none")
fx = fixtures.build(tempfile.mkdtemp())
print("fixtures build:", sorted(fx))
sys.exit(1 if failed or untested else 0)
