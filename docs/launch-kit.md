# Patchtrail launch kit

These are publication drafts, not announcements or releases. Replace the
repository and demo placeholders, verify all details against the final public
checkout, and publish only after the clean-install and CI checks pass.

## GitHub repository metadata

**Description**

> An educational coding-agent CLI that helps you understand a codebase and prepare thoughtful open-source contributions.

**Suggested topics**

`cli`, `python`, `coding-agent`, `llm`, `gemini`, `open-source`,
`developer-tools`

The name **Patchtrail** is a working name and has not been through a trademark
or name-availability review.

## v0.1.0 release draft

**Title:** `Patchtrail v0.1.0 — Learning coding agents and exploring open source`

**Release notes:**

Patchtrail is an educational Python CLI for exploring how coding-agent
harnesses work and for gathering facts before contributing to an open-source
project.

This initial release includes:

- A streamed Gemini REST adapter, tool registry, approval prompts, context
  tracking/compaction, and JSONL sessions.
- A Rich and prompt_toolkit terminal interface with a plain-terminal fallback.
- Repository contribution-guidance analysis, source mapping, history reports,
  GitHub issue ranking, optional code summaries, and local plan/PR-prep drafts.
- MIT licensing and a cross-platform GitHub Actions test workflow.

**Important:** this is a learning project, not a security sandbox. Review
repository-provided commands before approving them. Patchtrail does not push,
fork, open pull requests, or post comments. Only Gemini is currently supported.

Publish this release only after the public repository URL is known, the CI
matrix has passed, and the name and license attribution have been reviewed.

## Short launch post draft

> I built Patchtrail to learn coding-agent harnesses from the inside: direct
> Gemini REST calls, streaming/tool-call loops, permissions, context
> compaction, and a terminal UI. It also explores contribution docs, code
> structure, Git history, and possible starter issues so a contributor can
> understand a repository before changing it.
>
> It is an educational project, not a secure sandbox: approved shell commands
> run with your user privileges. It does not publish PRs or comments. I’d love
> feedback on the install experience and what was confusing.
>
> Code: [repository URL]  
> Demo: [demo URL]

Before posting to a community, read its current self-promotion rules and tailor
the post rather than cross-posting identical text.

## Blog post outline

**Working title:** *What I Learned Building a Coding Agent from Scratch*

1. **The goal:** learn the harness rather than hide it behind an agent
   framework.
2. **The loop:** serialize messages and tool schemas, stream the response,
   execute calls locally, and return tool results.
3. **The provider boundary:** keep provider-specific REST conversion behind an
   `LLMClient` interface.
4. **Context is a budget:** token metadata is useful, character estimates are
   approximate, and compaction trades fidelity for room.
5. **Permissions are not a sandbox:** path checks help, but an approved shell
   command still has the user's privileges.
6. **Facts versus summaries:** use Git, parsers, and APIs for exact facts; use
   the model only for bounded explanations and summaries.
7. **What is unfinished:** one provider, heuristic history/issue signals, and
   no claim that the project is production-ready.
8. **What I want feedback on:** first-run setup, Windows terminal behavior,
   helpful repository evidence, and confusing permissions.

Add a short real terminal recording and links to the repository/release after
they exist. Avoid showing keys or private repository contents.

## Candidate good-first-issue drafts

The source workspace used to prepare these drafts has no GitHub remote, so no
issues or labels have been created. Once the public repository exists, create
the `good first issue` and `help wanted` labels, confirm each item is still
valid, then publish selected drafts.

### Add a TSX parser golden test

**Suggested labels:** `good first issue`, `help wanted`

The TSX grammar is supported by the repository parser, but the golden parser
tests currently cover Python, JavaScript, and TypeScript rather than TSX.
Please add a small TSX fixture with an exported component and a type/interface,
then assert that `parse_symbols` reports the expected symbols and imports.

**Acceptance criteria**

- Add a representative `.tsx` fixture under `tests/fixtures/`.
- Add a focused assertion using the existing parser golden-test pattern.
- The test passes without network access or a model API key.

### Complete slash-command suggestions for `/oss`

**Suggested labels:** `good first issue`, `help wanted`

The input completer suggests top-level commands, but does not guide users
through the existing `/oss` subcommands and their argument shapes. Extend the
completion behavior so users can discover `/oss analyze`, `/oss map`,
`/oss history`, `/oss issues`, `/oss summarize`, `/oss plan`, and
`/oss pr-prep`.

**Acceptance criteria**

- Add focused completion tests for at least the `/oss ` prefix and a partial
  subcommand.
- Include descriptions where the existing completion API supports them.
- Do not change slash-command execution behavior.

### Paginate GitHub issue search

**Suggested labels:** `good first issue`, `help wanted`

The issue finder currently requests one page of up to 100 open issues. Add
bounded pagination so qualifying issues on later pages can be considered
without making unbounded requests.

**Acceptance criteria**

- Add a documented page/request cap.
- Preserve ETag/cache behavior and report quota information.
- Add mocked tests for a multi-page response and for stopping at the cap.
- Do not make network calls in the unit tests.
