import docx
doc = docx.Document()
doc.add_heading("Memo", 0)
for line in ["To: All staff", "From: IT team", "Date: 9 December 2026", "Subject: VPN maintenance"]:
    doc.add_paragraph(line)
doc.add_paragraph("The VPN will be unavailable on Saturday 12 December 2026 from 08:00 to 12:00 for maintenance.")
doc.add_paragraph("Please save your work beforehand. Contact the IT help desk with any questions.")
doc.save(OUTPUT_DOCX)
print("memo saved: title, 4 header lines, 2 paragraphs")
