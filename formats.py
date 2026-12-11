"""Supported document formats (shared by the API, worker and executor)."""
FORMATS = {
    "docx": {
        "ext": ".docx",
        "mime": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "prompt": "system.md",
        "helper": "docxhelpers",
        "in_var": "INPUT_DOCX",
        "out_var": "OUTPUT_DOCX",
    },
    "xlsx": {
        "ext": ".xlsx",
        "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "prompt": "xlsx.md",
        "helper": "xlsxhelpers",
        "in_var": "INPUT_XLSX",
        "out_var": "OUTPUT_XLSX",
    },
}
