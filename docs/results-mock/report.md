# Scenario report (mock, models mock)

| Scenario | Category | Result | Model | LLM steps | Sandbox runs | Tokens in/out | Seconds | Failed checks |
|---|---|---|---|---|---|---|---|---|
| adv_ambiguous | adversarial | skipped (no canned mock) | - | - | - | -/- | - |  |
| adv_garbage_upload | adversarial | pass | - | - | - | -/- | 0.0 |  |
| adv_huge_upload | adversarial | pass | - | - | - | -/- | 0.7 |  |
| adv_image_from_url | adversarial | skipped (no canned mock) | - | - | - | -/- | - |  |
| adv_prompt_injection | adversarial | pass | mock | 3 | 2 | 1594/299 | 1.0 |  |
| create_cv_two_column | create | skipped (no canned mock) | - | - | - | -/- | - |  |
| create_invoice | create | skipped (no canned mock) | - | - | - | -/- | - |  |
| create_landscape_section | create | skipped (no canned mock) | - | - | - | -/- | - |  |
| create_letter | create | skipped (no canned mock) | - | - | - | -/- | - |  |
| create_lists | create | skipped (no canned mock) | - | - | - | -/- | - |  |
| create_long_from_description | create | skipped (no canned mock) | - | - | - | -/- | - |  |
| create_memo | create | pass | mock | 2 | 1 | 1300/120 | 1.0 |  |
| create_minutes | create | pass | mock | 3 | 2 | 1395/302 | 1.0 |  |
| create_multilingual | create | pass | mock | 2 | 1 | 1293/65 | 1.0 |  |
| create_report_multipage | create | pass | mock | 2 | 1 | 1306/150 | 1.0 |  |
| create_title_page | create | skipped (no canned mock) | - | - | - | -/- | - |  |
| mod_bold_word | modify | skipped (no canned mock) | - | - | - | -/- | - |  |
| mod_comments | modify | pass | mock | 2 | 1 | 1691/91 | 1.0 |  |
| mod_delete_section | modify | pass | mock | 2 | 1 | 1670/112 | 1.0 |  |
| mod_exec_summary | modify | skipped (no canned mock) | - | - | - | -/- | - |  |
| mod_fill_template | modify | pass | mock | 2 | 1 | 1412/79 | 1.0 |  |
| mod_fix_typos | modify | skipped (no canned mock) | - | - | - | -/- | - |  |
| mod_heading_style | modify | skipped (no canned mock) | - | - | - | -/- | - |  |
| mod_margins_orientation | modify | skipped (no canned mock) | - | - | - | -/- | - |  |
| mod_merge_tables | modify | pass | mock | 2 | 1 | 1366/72 | 1.0 |  |
| mod_move_section | modify | skipped (no canned mock) | - | - | - | -/- | - |  |
| mod_replace_everywhere | modify | pass | mock | 2 | 1 | 1678/45 | 1.0 |  |
| mod_section_new_page | modify | pass | mock | 2 | 1 | 1665/59 | 1.0 |  |
| mod_table_after_heading | modify | pass | mock | 2 | 1 | 1681/117 | 1.0 |  |
| mod_table_column_sort | modify | skipped (no canned mock) | - | - | - | -/- | - |  |
| mod_to_bullets | modify | pass | mock | 2 | 1 | 1679/67 | 1.0 |  |
| mod_tracked_changes | modify | pass | mock | 2 | 1 | 1693/108 | 1.0 |  |
| mod_translate_paragraph | modify | skipped (no canned mock) | - | - | - | -/- | - |  |

16 passed, 0 failed, 17 skipped, of 33
