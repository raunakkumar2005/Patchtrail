# Contributing to Patchtrail

Thanks for your interest in improving Patchtrail. Contributions should help
people understand coding-agent harnesses or make open-source contribution work
more transparent and approachable.

## Before you start

- Check existing issues and pull requests before starting substantial work.
- For a large change, open an issue first to discuss the approach.
- Keep changes focused and explain the user-visible behavior they affect.
- Do not add credentials, private repository data, or session transcripts.
- Do not add features that push, fork, open pull requests, or post comments
  automatically. Actions affecting a repository should remain reviewable and
  under the user's control.

## Development setup

Use Python 3.11 or newer. From the repository root, create and activate a
virtual environment, then install the project and development dependencies:

```bash
python -m venv .venv
```

Activate it using the command for your shell:

```bash
# macOS/Linux
source .venv/bin/activate

# Windows PowerShell
.\.venv\Scripts\Activate.ps1
```

Then install and test:

```bash
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
python -m pytest -q
```

Tests should not require a live Gemini key or GitHub token. Use mocks and
temporary repositories for tests that exercise network or Git behavior.

## Change expectations

- Follow the existing Python style: type hints, small focused modules, and
  explicit errors.
- Add focused tests for new behavior and regressions.
- Keep model-dependent summaries separate from deterministic repository facts.
- Preserve permission checks for tools that write files, execute commands, or
  create local branches.
- Update the README when commands, setup, permissions, privacy behavior, or
  supported platforms change.
- Do not include real API keys, access tokens, private keys, `.agent/` data, or
  `.env` files in a commit.

## Pull requests

Before opening a pull request:

1. Run `python -m pytest -q`.
2. Review the complete diff and remove generated files or local data.
3. Describe the motivation, behavior change, tests run, and any known
   limitations.
4. Mention any model/provider interaction or repository content sent outside
   the local machine.

By submitting a contribution, you agree that it is provided under the
project's MIT License.
