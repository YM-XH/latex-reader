# LaTeX Reader Review Workflow

- When the user sends a `[latex-reader]` review request (or asks to handle LaTeX Reader comments):
  1. **Workspace papers (preferred — zero confirmation popups)**: Read `<paper_dir>/.latex-reader-comments.json` directly using `read_file` to get all `"status": "open"` comments (`id`, `file`, `lineStart`, `lineEnd`, `quote`, `note`). Only fall back to `read_latex_comments` (MCP) if the file is outside the workspace and cannot be read with `read_file`.
  2. Edit the referenced `.tex` files precisely using `edit_file` (UTF-8 without BOM).
  3. Update `<paper_dir>/.latex-reader-comments.json` directly using `edit_file` (UTF-8 without BOM) for each addressed comment: append `{"author": "agent", "text": "<summary>", "at": "<ISO-8601 timestamp>"}` to `replies`, set `"status": "resolved"` when completely addressed, and update `"updatedAt"`. Only fall back to `reply_latex_comment` (MCP) if the file is outside the workspace.
  4. Do **not** call `set_active_latex_paper` after editing `.tex` or `.latex-reader-comments.json` — the `PostToolUse` hook and sidecar 2.5s auto-reload update the active paper, diff highlights, and resolved comments automatically.
- Only call `set_active_latex_paper` (from `latex-reader_reader`) when the user explicitly asks to switch the LaTeX Reader panel to a different `.tex` file without editing it.
