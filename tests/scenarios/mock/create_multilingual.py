import docx
doc = docx.Document()
doc.add_heading("Keeled / Sprachen", 1)
doc.add_paragraph("Tõnu sõi õuna ja jõi jäätist.")
doc.add_paragraph("Die Größe der Übung ist schön.")
doc.add_paragraph("שלום עולם ✅ 🚀")
doc.save(OUTPUT_DOCX)
print("3 paragraphs saved")
