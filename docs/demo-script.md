# Patchtrail demo recording

This outline is designed for a 45-60 second terminal recording. Record it only
after cloning the public repository and checking that the selected target repo
currently has issues with `good first issue` or `help wanted` labels.

## Before recording

1. Use a clean terminal window with a readable font and a project checkout
   prepared for `/oss analyze`.
2. Install Patchtrail from the checkout and set `GEMINI_API_KEY` in the shell
   without displaying it. The CLI currently requires the key at startup, even
   when demonstrating slash commands that do not call Gemini.
3. `GITHUB_TOKEN` is optional for public repositories. If set, do not show the
   token or shell environment in the capture.
4. Run both commands once before recording. Choose a public repo that currently
   returns useful issue results; issue labels and rankings change over time.
5. Disable terminal notifications and close windows that may show credentials,
   private source, session history, or personal information.

## 55-second walkthrough

**0:00-0:07 — Introduce the project**

Show the Patchtrail welcome banner. Say: “Patchtrail is a learning coding-agent
CLI that helps contributors understand a repository before they start.”

**0:07-0:24 — Show contribution rules**

Run:

```text
/oss analyze
```

Briefly point out the detected contribution documents, test/lint commands, and
AI contribution-policy warning/evidence when present. Explain that these are
repository facts with source paths, not model guesses.

**0:24-0:43 — Find possible starter issues**

Run the already-verified command for the chosen repository:

```text
/oss issues OWNER/REPOSITORY
```

Show the ranked table, score breakdown, claim evidence, and GitHub quota/cache
status. Say that the score is a heuristic and issue status should be checked on
GitHub.

**0:43-0:55 — End with the safety boundary**

Point out that Patchtrail prepares information and drafts but does not open
pull requests or post comments. Mention that write and command tools require
permission and that approved shell commands are not sandboxed.

## Capture and publish checks

- OBS Studio can record the terminal window on Windows, macOS, and Linux. Crop
  to the terminal and keep output legible; a short GIF can be exported from the
  edited recording if desired.
- Do not record API-key entry, environment-variable values, private repository
  content, or session files.
- Review the recording with audio before sharing. Confirm it contains no
  credentials, private paths, notifications, or inaccurate claims.
- Add the final recording link to the README only after it has been reviewed
  and uploaded by the project owner.
