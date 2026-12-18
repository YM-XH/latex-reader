# LaTeX Reader Review Workflow (Codex / Generic AI Agents)

- When the user sends a `[latex-reader]` review request (or asks to handle LaTeX Reader comments):
  1. Read `<paper_dir>/.latex-reader-comments.json` directly using built-in file tools to inspect all `"status": "open"` comments (`id`, `file`, `lineStart`, `lineEnd`, `quote`, `note`).
  2. Edit the referenced `.tex` files precisely (UTF-8 without BOM), strictly following each comment's location and intent.
  3. Update `<paper_dir>/.latex-reader-comments.json` (UTF-8 without BOM) for each addressed comment: append `{"author": "agent", "text": "<concise summary>", "at": "<ISO-8601 timestamp>"}` to `replies`, set `"status": "resolved"` when completely addressed, and update `"updatedAt"`.
  4. Do not call external MCP refresh tools after editing — the LaTeX Reader viewer polls file changes automatically every few seconds and hot-reloads diff highlights and resolved comments.
