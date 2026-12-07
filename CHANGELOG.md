# Changelog

## Unreleased

- Install as a command: `pipx install git+https://github.com/kageyama-ai/omoidasu`, or try it with `uvx --from git+https://github.com/kageyama-ai/omoidasu omoidasu <words>` (`pyproject.toml`; still standard library only).
- Tests (pytest) on made-up logs and notes: indexing, recall with surrounding lines, ordering, empty input, malformed lines.
- CI: pytest on Ubuntu, Windows and macOS with Python 3.10 to 3.14.
- Claude Code skill example: `examples/claude-code/skills/omoidasu/SKILL.md`.
- Two-character words now use a bigram side index (`ep_bigram`, no copy of the text), so old entries are no longer missed; added automatically to existing DBs on the first run.
- Conversation text is masked with the same secret shapes as tool calls before it is stored; `--build` prints how many were masked. Key names with a prefix or camel case (`GITHUB_TOKEN=`, `accessToken`) are covered.
- Conversations from the current project get a small ranking bonus (x1.05); `--all-projects` turns it off.

## 0.2.0

- DB folder 0700 and DB/-wal/-shm 0600 on POSIX (no-op on Windows).
- Common secret shapes are masked in recorded tool calls before storing.
- Links outside the given folders are not followed; `--extra` takes folders or .md files only.
- Config types are validated (fall back to defaults); config paths are relative to the config file.
- Malformed JSON lines are skipped; size caps for log lines (16 MB) and notes (2 MB).
- Full session ids as keys (shown as 8 characters).
- `--prune` forgets sessions whose log was deleted.
- Terminal control characters are stripped before printing; LIKE wildcards are escaped.
- Empty cue words stop with usage; `--label` takes several ROLE=TEXT values.

## 0.1.0

- First release: local recall for Claude Code logs and memory notes with SQLite FTS5 (trigram), surrounding lines, forgetting curve and reinforcement.
