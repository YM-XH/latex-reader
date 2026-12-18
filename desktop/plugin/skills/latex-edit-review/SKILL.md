---
name: latex-edit-review
description: Use before editing a local LaTeX paper in any project, including direct .tex edits, applying changes to the manuscript, 修改到正文、改摘要、改论文、处理 LaTeX 批注. Capture the original and show the actual changes in the current ChatGPT sidebar after saving.
---

For each existing paper that the user wants edited, identify the absolute main .tex path and call LaTeX Reader's begin_latex_edit once before the first write. Keep its edit_id. Use ordinary editing tools for the requested changes. For a read-only discussion or if the user declined review, skip this workflow.

When edits are complete, call review_latex_changes with tex_path and edit_id. When no edit_id is available, use the hook's review_id or tex_path. If the edits were reverted or unchanged, skip the preview. If the only available comparison is the last observed save, call it that. Never claim the review opened based on a tool response alone.

Show the review inside the current ChatGPT conversation before finishing. Use the panel.url from the review result. Only if missing, call open_latex_reader with the same tex_path. Reuse the returned URL in the visible ChatGPT in-app browser, or create a visible in-app tab if absent. Keep the tab as a deliverable. Check that the displayed paper and changes match, expanding the review button if collapsed. If the in-app browser is unavailable, use the inline review card and report the limitation. Never launch a standalone window or post a localhost link.
