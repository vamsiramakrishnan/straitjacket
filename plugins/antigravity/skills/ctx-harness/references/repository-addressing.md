# Repository addressing

- `repo:` resolves to the active workspace root.
- Paths are always repo-relative in model-visible output.
- In multi-root sessions, use `ws:<alias>/repo:<path>` when the target cannot be inferred.
- Search respects `.gitignore` plus `.ctxignore` by default, and built-in secret/metadata denials (including `.git/**`) always block capture and edits.
- Returned repository evidence is snapshot-on-read and remains retrievable after the working file changes.
- Symlinks that escape the workspace (including multi-hop chains that bounce outside) are rejected unless explicitly authorized.
- Nested Git repositories are separate workspaces by default; linked Git worktrees resolve the common Git directory (`commondir`) and share one `workspace_id` and immutable CAS store (`blobs/`, `manifests/`, `catalog.sqlite3`), so `run:<id>`, `blob:<id>`, and `checkpoint:<id>` handles transfer across worktrees while mutable search/facts/SCIP indexes stay isolated per worktree.
- Set `CTX_PRIVATE_LEDGERS_ALL=1` (or `CTX_PRIVATE_LEDGER_PREFIXES`) to keep session ledgers inside the store instead of writing `.ctx/` files into a working tree (preserves git-clean worktrees).
- Set `CTX_WINDOW_FILE` to feed external context-window fill telemetry (from a gateway or proxy) so hooks tighten budgets under pressure and prompt `ctx checkpoint` at `>= 80%` fill.
