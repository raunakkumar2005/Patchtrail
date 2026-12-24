"""Collect issue/PR pairs for the OSSPlan retrieval benchmark.

Selection is mechanical, so nobody chooses cases by how well they score: for
each project, take the most recently merged pull requests before a cutoff that
close exactly one earlier issue, change 1-10 files, and touch at least one file
that already existed. The base is the merge commit's first parent, which an
ordinary clone of the default branch contains.

Needs GITHUB_TOKEN (public read access) for GitHub's GraphQL API.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx

QUERY = """
query($search: String!, $cursor: String) {
  search(query: $search, type: ISSUE, first: 50, after: $cursor) {
    pageInfo { hasNextPage endCursor }
    nodes { ... on PullRequest {
      number mergedAt createdAt baseRefName
      author { __typename }
      files(first: 11) { totalCount nodes { path } }
      closingIssuesReferences(first: 2) {
        totalCount
        nodes { number title body createdAt repository { nameWithOwner } }
      }
      mergeCommit { oid }
    } }
  }
}
"""


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True,
        text=True, encoding="utf-8", errors="replace",
    )
    return result.stdout.strip()


def clone(project: str, repos_dir: Path) -> Path:
    target = repos_dir / project.replace("/", "__")
    if not target.exists():
        subprocess.run(
            ["git", "clone", "--quiet", f"https://github.com/{project}.git", str(target)],
            check=True,
        )
    return target


def post(client: httpx.Client, variables: dict[str, Any]) -> httpx.Response:
    for attempt in range(5):
        try:
            response = client.post(
                "https://api.github.com/graphql",
                json={"query": QUERY, "variables": variables},
            )
            response.raise_for_status()
            return response
        except httpx.TransportError:
            if attempt == 4:
                raise
            time.sleep(2**attempt)
    raise AssertionError("unreachable")


def usable(
    pull: dict[str, Any], project: str, repo: Path, default: str
) -> dict[str, Any] | None:
    issues = pull["closingIssuesReferences"]
    changed = pull["files"]
    if (
        issues["totalCount"] != 1
        or not 1 <= changed["totalCount"] <= 10
        or not pull["mergeCommit"]
        or pull["baseRefName"] != default
        or (pull["author"] or {}).get("__typename") == "Bot"
    ):
        return None
    issue = issues["nodes"][0]
    if (
        issue["repository"]["nameWithOwner"].casefold() != project.casefold()
        or issue["createdAt"] >= pull["createdAt"]
    ):
        return None
    merge = pull["mergeCommit"]["oid"]
    files = sorted(node["path"] for node in changed["nodes"])
    try:
        base = git(repo, "rev-parse", f"{merge}^1")
        actual = git(repo, "diff", "--name-only", "--no-renames", base, merge)
        # A mismatch means a multi-commit rebase, whose parent has part of the fix.
        if sorted(actual.splitlines()) != files:
            return None
        existing = set(git(repo, "ls-tree", "-r", "--name-only", base).splitlines())
    except subprocess.CalledProcessError:
        return None
    if not existing.intersection(files):
        return None
    return {
        "project": project,
        "issue": issue["number"],
        "pr": pull["number"],
        "base_commit": base,
        "title": issue["title"],
        "body": issue["body"],
        "files": files,
    }


def collect(
    client: httpx.Client, project: str, repo: Path, cutoff: str, count: int
) -> list[dict[str, Any]]:
    default = git(repo, "rev-parse", "--abbrev-ref", "origin/HEAD").removeprefix("origin/")
    search = (
        f"repo:{project} is:pr is:merged linked:issue merged:<{cutoff} sort:created-desc"
    )
    cases: list[dict[str, Any]] = []
    seen: set[int] = set()
    cursor = None
    while len(cases) < count:
        response = post(client, {"search": search, "cursor": cursor})
        payload = response.json()
        if payload.get("errors"):
            raise RuntimeError(payload["errors"][0]["message"])
        page = payload["data"]["search"]
        for pull in page["nodes"]:
            case = usable(pull, project, repo, default)
            if case and case["issue"] not in seen and len(cases) < count:
                seen.add(case["issue"])
                cases.append(case)
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]
    return cases


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--development", nargs="*", default=[], metavar="OWNER/REPO")
    parser.add_argument("--holdout", nargs="*", default=[], metavar="OWNER/REPO")
    parser.add_argument("--repos-dir", required=True, type=Path)
    parser.add_argument("--cutoff", required=True, help="Merged before YYYY-MM-DD")
    parser.add_argument("--per-project", type=int, default=8)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        parser.error("set GITHUB_TOKEN")
    args.repos_dir.mkdir(parents=True, exist_ok=True)

    cases: list[dict[str, Any]] = []
    with httpx.Client(
        headers={"Authorization": f"Bearer {token}"}, timeout=15
    ) as client:
        for split, projects in (
            ("development", args.development), ("holdout", args.holdout),
        ):
            for project in projects:
                found = collect(
                    client, project, clone(project, args.repos_dir),
                    args.cutoff, args.per_project,
                )
                cases += [{**case, "split": split} for case in found]
                print(f"{project}: {len(found)} {split} cases")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(cases, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
