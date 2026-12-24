# Patchtrail

[![Tests](https://github.com/raunakkumar2005/Patchtrail/actions/workflows/tests.yml/badge.svg)](https://github.com/raunakkumar2005/Patchtrail/actions/workflows/tests.yml)

> Find an open-source issue you can fix, see which files it touches, and prepare
> a careful pull request, all from your terminal.

![Patchtrail ranking pytest issues, planning a fix in HTTPX, and answering a question about the code](https://raw.githubusercontent.com/raunakkumar2005/Patchtrail/main/demo/patchtrail.gif)

Patchtrail is a coding agent for people making their first open-source
contributions. It gathers the facts that are usually scattered (project rules, test
commands, unfamiliar code, whether an issue is already taken) and drafts a plan you
can review. You make every decision: it never pushes, opens pull requests, or posts
comments.

It is also a small, readable example of how coding agents work. It is written in
Python and calls the Gemini API directly, with no agent framework.

## What you can do

| You want to | Run |
| --- | --- |
| Find beginner-friendly issues and see which look taken | `/oss issues owner/repo` |
| Learn a project's contribution rules and required checks | `/oss analyze` |
| See which files to read first | `/oss map` |
| Find the files an issue is about, on a new local branch | `/oss plan <issue>` |
| Run the project's checks and draft a pull request | `/oss pr-prep` |
| Ask about the code or have it edited, with your approval | just type |

In tests on 48 real issues from six projects, `/oss plan` listed at least one of the
files changed by the real fix in its top five for 42 of them.
[See how that was measured](https://github.com/raunakkumar2005/Patchtrail/blob/main/benchmarks.md), including where it does badly.

## Contents

- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Using the CLI](#using-the-cli)
- [Configuration](#configuration)
- [Permissions and safety](#permissions-and-safety)
- [Privacy and local data](#privacy-and-local-data)
- [Architecture](#architecture)
- [Development and tests](#development-and-tests)
- [Limitations](#limitations)
- [Troubleshooting](#troubleshooting)
- [Contributing](https://github.com/raunakkumar2005/Patchtrail/blob/main/CONTRIBUTING.md) and [changelog](https://github.com/raunakkumar2005/Patchtrail/blob/main/CHANGELOG.md)

## Requirements

- Python 3.11 or newer.
- Optional: a free Gemini API key from
  [Google AI Studio](https://aistudio.google.com/app/apikey), to ask questions about
  the code and use `/oss summarize`. Everything else works without one.
- Git for repository mapping, history, and local branch operations.
- Bash on `PATH` to use the agent's `Bash` tool or run commands in PR prep.
  On Windows, Git for Windows provides Git Bash.
- Network access for Gemini and GitHub API requests.

Gemini's free limits and available models change, so check Google AI Studio for the
current ones.

## Quick start

Install it with [pipx](https://pipx.pypa.io/stable/installation/), which keeps it
separate from your other Python packages:

```shell
pipx install git+https://github.com/raunakkumar2005/Patchtrail.git
```

Then open a terminal in any project you want to contribute to:

```shell
patchtrail
```

Try `/oss analyze` first, or `/oss issues owner/repo` to look for an issue. Neither
needs an API key. To update later, run `pipx upgrade patchtrail`.

### Ask questions about the code

Set a [free Gemini key](https://aistudio.google.com/app/apikey) in the terminal, then
start `patchtrail` again. These commands ask for the key without showing it or saving
it in your shell history.

PowerShell:

```powershell
$secureKey = Read-Host "Gemini API key" -AsSecureString
$env:GEMINI_API_KEY = [System.Net.NetworkCredential]::new("", $secureKey).Password
Remove-Variable secureKey
```

macOS and Linux:

```bash
printf "Gemini API key: "; read -rs GEMINI_API_KEY; echo; export GEMINI_API_KEY
```

The key lasts until you close the terminal, and programs started from it can read it.
Patchtrail does not load `.env` files. Do not put the key in the repository,
`AGENT.md`, or a permissions file.

### Tell me how it went

Type `/feedback` to open a short form on GitHub. It fills in your Patchtrail, system,
and Python versions, and nothing is sent until you submit it.

## Using the CLI

Start in the repository you want the agent to work in:

```powershell
patchtrail --project-root .
```

### Input and built-in commands

- **Enter** sends your message. **Ctrl+J** or **Alt+Enter** adds a line.
- **Tab** completes commands, and **Up** and **Down** bring back earlier messages.
- **Esc** or **Ctrl+C** stops a reply, including a stalled request or a running
  shell command. It also stops `/oss summarize` and `/oss pr-prep` part-way.
- **Ctrl+D** or `/exit` exits and shows the command that continues the session.
- Permission prompts accept `y` (allow once), `a` (allow this exact tool and
  resource for the current process session), or `n` (deny).

Slash commands:

| Command | Action |
| --- | --- |
| `/help` | Show command help. |
| `/clear` | Clear visible terminal output. |
| `/expand [id]` | Show the full output of a tool, the latest by default. |
| `/plan add <task>` | Add an item to the local checklist. |
| `/plan done <id>` | Mark a checklist item complete. |
| `/plan list` | Show the local checklist. |
| `/tree` | Show the project's folders and files. |
| `/issues` | Show the last list of issues again. |
| `/theme <name>` | Change colors: `dark`, `light`, `high-contrast`, or `colorblind-safe`. |
| `/feedback` | Open a short feedback form on GitHub. |
| `/oss ...` | Run an open-source repository workflow (below). |

### Open-source repository commands

| Command | What it does |
| --- | --- |
| `/oss analyze` | Find contribution guidance, templates, license/security documents, common CI commands, commit-subject examples, and possible AI/LLM policy wording. Returns evidence and a checklist; it does not ask the model to invent repository facts. |
| `/oss map` | Index Python, JavaScript, JSX, TypeScript, and TSX symbols/import strings; identify likely entry points; show a suggested reading order. |
| `/oss history [count]` | Analyze a sample of recent Git history for frequently changed files, approximate directory authorship, commit size, and files changed together. |
| `/oss issues <owner/repo>` | Find the repository's beginner-friendly labels, then rank the open issues that carry them. Assigned issues are excluded. Linked pull requests and possible claim comments are shown as evidence, not treated as definitive status; issues that were not checked show `unknown`. |
| `/oss summarize [count]` | Ask permission, then ask Gemini for bounded file, directory, and repository summaries, with a local cache and progress display. The optional count limits files processed. |
| `/oss plan <issue>` | Ask permission, create a local branch (or return to it), rank the source, test, docs, and config files most related to the issue, and draft a reproduction, approach, and test strategy. Accepts pasted text, `123`, `owner/repo#123`, or an issue URL; a bare number uses the `upstream` or `origin` GitHub remote. It does not implement the issue. |
| `/oss pr-prep` | Show the exact CI commands and ask permission, run up to 12 of them, then draft commit/PR text from the changed files and results. Commands that may rewrite files or need GitHub Actions values are skipped and listed. It does not push, fork, open a PR, or comment. |

The map skips common generated/vendor directories and is bounded to 2,000 source
files; `/oss plan` searches up to 20,000 files and is not limited by the map. Its
ranking is a starting point, not an answer.

GitHub issue search reads up to 300 open issues for each of up to five matching
labels, and reuses results for ten minutes. Claims are checked for the
highest-ranked issues only. Comments such as “I'll take this” are weak hints, not
proof that work is claimed.

`/oss summarize` sends source excerpts to the configured model provider.
Private-repository confirmation is required when `--private-repo` is used or
`GITHUB_REPOSITORY_PRIVATE=true` is set. The tool does not automatically detect
whether a local checkout is private; set one of those options yourself when
appropriate.

### Sessions and project instructions

Sessions are stored as one JSON message per line under
`.agent/sessions/<UUID>.jsonl` in the selected project:

```powershell
patchtrail --project-root . --list-sessions
patchtrail --project-root . --resume <SESSION_ID>
```

The root `AGENT.md`, if present, is appended to the system prompt after base
instructions and environment information. Use `--show-prompt` to inspect the
assembled prompt. A resumed session uses the prompt snapshot saved with it.
Do not put secrets in `AGENT.md` or session messages.

## Configuration

| Environment variable | Purpose | Default |
| --- | --- | --- |
| `GEMINI_API_KEY` | Gemini API key for questions, edits, and `/oss summarize`. | None |
| `GEMINI_MODEL` | Gemini model name used by chat and repository summaries. | `gemini-2.5-flash` |
| `GITHUB_TOKEN` | Optional bearer token for GitHub issue queries; can provide access to private repositories and a higher API quota. | Unauthenticated public API |
| `GITHUB_REPOSITORY_PRIVATE` | Set to `true` to require confirmation before source is sent for repository summarization. | `false` |

Gemini requests send the key in the `x-goog-api-key` HTTP header. `--debug-http`
prints request payloads and streamed response JSON to stderr; it does not print
the request headers or API key. Treat debug logs as potentially sensitive
anyway, because prompts and model responses may contain project content.

### GitHub token setup

`GITHUB_TOKEN` is optional for public repositories. Without it, `/oss issues`
uses GitHub's unauthenticated public API quota. If you need a higher quota or
want to query a private repository, create a **fine-grained personal access
token** in GitHub settings. Restrict it to the repository or repositories you
intend to query and grant **Issues: Read-only** access. The token must have
access to the selected private repository; do not grant write permissions.

Set the token in the same shell that launches the CLI. In PowerShell, this
secure prompt avoids echoing the token:

```powershell
$secureToken = Read-Host "GitHub token" -AsSecureString
$env:GITHUB_TOKEN = [System.Net.NetworkCredential]::new("", $secureToken).Password
Remove-Variable secureToken
patchtrail --project-root .
```

In macOS, Linux, or Bash:

```bash
export GITHUB_TOKEN="$(python -c 'import getpass; print(getpass.getpass("GitHub token: "))')"
patchtrail --project-root .
unset GITHUB_TOKEN
```

When finished in PowerShell, clear it with `Remove-Item Env:GITHUB_TOKEN` or
close the shell. The CLI sends this value as a bearer token to `api.github.com`
for issue and timeline requests. Do not put it in source code, prompts, command
arguments, or a committed `.env` file. This project does not load `.env` files.

### Command-line options

Run `patchtrail --help` for the current CLI help. Before installing the
console-script entry point, use `python -m agent_cli.main --help` from the
source checkout. The options are:

| Option | Description |
| --- | --- |
| `--project-root PATH` | Root used by file tools and repository analysis. Defaults to the current directory. |
| `--version` | Show the installed version. |
| `--permissions PATH` | Load JSON permission rules from a file. |
| `--debug-http` | Print Gemini request and streamed response JSON to stderr. |
| `--context-window-tokens N` | Set the local context-usage budget. Defaults to `1000000`. |
| `--compaction-threshold FRACTION` | Compact when context usage passes this fraction. Defaults to `0.8`. |
| `--list-sessions` | List saved sessions for this project and exit; does not need a Gemini key. |
| `--max-iterations N` | Model calls allowed in one turn before the agent stops. Defaults to `50`. |
| `--resume SESSION_ID` | Resume a session listed with `--list-sessions`. |
| `--show-prompt` | Print the assembled system prompt at startup. |
| `--theme NAME` | Save and use `dark`, `light`, `high-contrast`, or `colorblind-safe`. |
| `--private-repo` | Require confirmation before sending repository source to Gemini for summarization. |

## Permissions and safety

Reads and repository-analysis tools are automatically allowed. `Write`, `Edit`,
`Bash`, `WebFetch`, `OSSPlan`, `OSSPRPrep`, and `OSSSummarize` require an
interactive decision unless a permission rule allows or denies them. `Edit` and `Write` show a
preview. File paths are resolved and must remain inside the selected project
root, including after resolving `..` and symlinks.

An optional permission file uses ordered rules; the first matching rule wins:

```json
{
  "rules": [
    { "tool": "Read", "pattern": "\\.env$", "decision": "deny" },
    { "tool": "Write", "pattern": "\\.md$", "decision": "allow" },
    { "tool": "Bash", "pattern": "^pytest(?:\\s|$)", "decision": "ask" }
  ]
}
```

Pass the file with `--permissions permissions.json`. Path patterns are tested
against both the native path and its forward-slash form. Files whose `Read` rule
is `deny` or `ask` are also left out of `Grep`, `/oss plan`, and
`/oss summarize`, and `/oss pr-prep` skips commands that a `Bash` rule denies.
`WebFetch` refuses hosts that resolve to private or internal addresses.

A permission rule is not a
sandbox. In particular:

- `Read` rules do not restrict Bash: an approved command can read any file.
- An approved Bash command runs with the current user's operating-system
  privileges and may access resources beyond the project root.
- The Bash deny-list covers only a small set of dangerous command patterns and
  can be bypassed by other commands or shell constructs.
- `/oss pr-prep` runs commands extracted from repository CI guidance after its
  tool permission is granted. Review repository scripts and commands before
  approving; they are code execution, not harmless inspection.
- Repository analysis is heuristic. Check its evidence and generated drafts
  before acting on them.

Use the agent only with projects and commands you trust. Keep backups and
review all proposed edits, commands, and generated text.

## Privacy and local data

- Gemini receives chat prompts, tool schemas, tool results, and—when
  `/oss summarize` is run—bounded source excerpts. Review provider terms and
  avoid sending sensitive code unless you are authorized to do so.
- The Gemini API key is held in an environment variable and sent in an HTTP
  header. Do not paste it into prompts, source files, screenshots, issue
  reports, or permission configuration.
- GitHub issue requests use the public REST API. An optional `GITHUB_TOKEN` is
  sent as a bearer token; never commit or share it.
- Session transcripts and repository caches are stored beneath `.agent/` in
  the target project. They can contain source excerpts and conversation data.
  Patchtrail adds a `.gitignore` inside `.agent/` so Git skips it, but files that
  were already committed stay tracked.
- Debug output can include prompt and response content even though it omits the
  API key.

## Architecture

```text
src/agent_cli/
  agent.py             agent loop, tool-call cycle, context accounting
  llm.py               provider-neutral LLMClient protocol
  gemini.py            direct Gemini REST/SSE adapter
  types.py             messages, tools, usage and model events
  events.py            typed agent/UI events
  tools.py             built-in tool registry and implementations
  permissions.py       path validation and allow/ask/deny policy
  context.py           token estimates and conversation compaction
  sessions.py          JSONL session persistence
  prompt.py            system prompt assembly
  ui/                  Rich renderer, prompt_toolkit input and widgets
  process.py           child processes: timeouts, cancellation, decoding
  workspace.py         .agent directory and exact file reads/writes
  oss/                 contribution, map, history, issues, summaries, prep
```

The UI subscribes to typed events from the agent; it does not own the model
loop. The provider interface keeps Gemini-specific request/response conversion
in the adapter, although only the Gemini adapter is currently included. The
repository summarization pipeline is separate from the normal agent tool-call
loop, while sharing the same provider client and usage accounting.

Preview the terminal UI without an API key:

```powershell
python scripts/fake_agent.py
```

## Development and tests

Clone the repository, install it with its development dependencies, and run the tests:

```bash
git clone https://github.com/raunakkumar2005/Patchtrail.git
cd Patchtrail
python -m venv .venv
source .venv/bin/activate   # PowerShell: .\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
python -m pytest -q
```

The deterministic tests use mocked model/GitHub responses where appropriate;
they do not require a live API key. Tree-sitter grammar packages are pinned in
`pyproject.toml` to keep parser behavior reproducible.

Useful focused test commands (PowerShell):

```powershell
python -m pytest -q tests\test_gemini.py
python -m pytest -q tests\test_permissions.py
python -m pytest -q tests\test_oss_contribution.py tests\test_oss_repo_history.py
python -m pytest -q tests\test_oss_summaries.py tests\test_oss_prep.py
```

### Demo recordings

The recording at the top is a real session, with waiting time shortened. A longer
[silent walkthrough](https://github.com/raunakkumar2005/Patchtrail/blob/main/demo/patchtrail-demo-silent.mp4) shows an earlier version of
the interface.

## Project status

Patchtrail is an early learning project under a working name. The [GitHub repository](https://github.com/raunakkumar2005/Patchtrail)
is public; a package and GitHub release have not been published. See [the
changelog](https://github.com/raunakkumar2005/Patchtrail/blob/main/CHANGELOG.md) for the prepared `0.1.0` scope and [contribution
guidance](https://github.com/raunakkumar2005/Patchtrail/blob/main/CONTRIBUTING.md) for local development.

## Limitations

- This is a learning project, not a security boundary or production-ready
  autonomous agent.
- Only Gemini is implemented as a provider. Additional adapters can implement
  `LLMClient`, but are not included.
- Repository maps collect symbol and import text; they do not resolve a
  complete language-aware local dependency graph.
- History ownership is inferred from sampled commit authors and touched
  directories, not `git blame`; hotspot and rewrite signals are approximate.
- Contribution-document and CI-command detection recognizes common formats;
  absence of a match does not prove a policy or command is absent.
- Issue scores and possible-claim signals are deterministic heuristics. Verify
  issue status and repository guidance directly before contributing.
- Plan and PR-prep output is a draft. It does not modify source code on your
  behalf, and the project cannot guarantee that repository-provided commands
  are safe.
- Provider quotas and free-tier availability are controlled by Google and may
  change.

## License

Patchtrail is distributed under the [MIT License](https://github.com/raunakkumar2005/Patchtrail/blob/main/LICENSE).

## Troubleshooting

### Patchtrail says it needs a Gemini API key

Set `GEMINI_API_KEY` in the same terminal that starts Patchtrail, as shown in
[Quick start](#ask-questions-about-the-code), then start it again.

### Gemini returns an HTTP error or rate limit

Check that the key is valid, the selected model is available to your account,
and your current API quota permits the request. The `--debug-http` option can
show request and response JSON, but logs may contain private prompt content.

### `Bash` is unavailable

Install Git for Windows and ensure its `bin` directory (containing `bash.exe`)
is on `PATH`, or run the CLI in an environment with Bash available.

### GitHub issue results are missing or quota-limited

The public API may have a low unauthenticated quota. Set `GITHUB_TOKEN` in the
launching shell to authenticate. Results are cached under `.agent/`; inspect
the displayed cache/quota status when a request fails or uses cached data.

### Rich UI does not start

The CLI intentionally uses plain input/output when stdin/stdout is not an
interactive terminal or `NO_COLOR` is present. Terminal emulators can also
differ in how they send Escape and control-key sequences.
