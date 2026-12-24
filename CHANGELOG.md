# Changelog

Notable changes to Patchtrail are recorded here. This project is in an early
learning release; APIs and behavior may change between versions.

## 0.1.0 - Unreleased

Prepared launch scope:

- Direct Gemini REST streaming behind a provider-neutral client interface.
- Tool registry, approval prompts, context tracking, compaction, and JSONL
  sessions.
- Rich and prompt_toolkit terminal interface with plain-terminal fallback.
- Local contribution-policy analysis, repository map and history, GitHub issue
  ranking, optional model summaries, and local plan/PR preparation.
- MIT licensing and a GitHub Actions CI matrix for Python 3.11-3.13 on Linux,
  macOS, and Windows.

Reliability and safety fixes made before release:

- Fixed `/oss plan` and `/oss pr-prep` hanging on their permission prompt, and
  `/oss pr-prep` crashing when it displayed results.
- `/oss plan` accepts issue numbers, `owner/repo#123`, URLs, and text containing
  apostrophes, and returns to an existing issue branch.
- `/oss pr-prep` shows its commands before approval, skips ones that rewrite files
  or need CI-only values, and drafts text from real changes and results.
- `/oss issues` searches by label with pagination and expires cached claims.
- `Read` rules also apply to search and analysis tools, `ask` rules work on
  read-only tools, and `OSSSummarize` now asks before sending source.
- `Edit` and `Write` keep a file's line endings; `Write` creates folders.
- Timeouts, Esc, and Ctrl+C stop whole process trees. `Grep` is time-limited and
  `WebFetch` refuses internal addresses.
- Cut-off or blocked Gemini replies are reported, dropped connections are retried,
  and parallel tool results are sent together.
- The per-turn limit is 50 model calls, set with `--max-iterations`.
- `/oss plan` has a new ranking that matches whole words, allows for file length,
  uses Git history, and also covers docs, config, and files beyond the map's
  2,000-file limit. `benchmarks.md` has held-out results and known weak spots.
- New terminal interface: replies, tool results, and approvals stay in the order they
  happened, above one status line. Approvals show up to 200 lines of a change.
- **Enter** now sends and **Ctrl+J** adds a line; before, Enter added a line.
- `/oss` commands show progress, print readable results instead of JSON, and suggest a
  next step. `/issues` works, and command completion covers `/oss` subcommands.
- Fixed finished lines being erased from the screen, and the status bar showing the
  wrong branch after `/oss plan`.
- GitHub requests reuse one connection and retry failed connects.
- Patchtrail starts without a Gemini key. Only questions, edits, and
  `/oss summarize` need one.
- `/feedback` opens a short GitHub form, and `--version` shows the version.
- The package is now named `patchtrail` and installs with one `pipx` command.
- Project scans no longer walk through `node_modules` and similar folders.

This entry describes the prepared source state. It does not mean a Git tag,
package release, or GitHub release has been published.
