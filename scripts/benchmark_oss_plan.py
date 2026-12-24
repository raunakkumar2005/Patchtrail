"""Measure how well OSSPlan finds the files that real fixes changed.

Every case runs at the commit before its fix landed, in its own temporary Git
worktree, with rankings compared against the files the merged pull request
changed. ``--repos-dir`` holds one full clone per project, named
``owner__repo``; ``--clone`` creates missing ones. Clones are never modified
apart from temporary worktrees and any base commits that must be fetched.

Tune only against the development split. The holdout projects are for checking
a finished change, not for choosing between variants.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import subprocess
import tempfile
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from itertools import repeat
from pathlib import Path
from typing import Any

from agent_cli.oss.prep import OSSPreparation

CUTOFFS = (5, 10)


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, check=False, capture_output=True,
        text=True, encoding="utf-8", errors="replace",
    )
    if result.returncode:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def prepare_repo(project: str, commits: set[str], repos_dir: Path, clone: bool) -> Path:
    repo = repos_dir / project.replace("/", "__")
    url = f"https://github.com/{project}.git"
    if not (repo / ".git").exists():
        if not clone:
            raise SystemExit(f"{repo} is missing; pass --clone to create it")
        subprocess.run(["git", "clone", "--quiet", url, str(repo)], check=True)
    # Some base commits are reachable only from a pull request, not a branch.
    missing = [
        commit for commit in sorted(commits)
        if subprocess.run(
            ["git", "cat-file", "-e", f"{commit}^{{commit}}"], cwd=repo,
            capture_output=True, check=False,
        ).returncode
    ]
    if missing:
        git(repo, "fetch", "--quiet", url, *missing)
    return repo


def common_files(worktree: Path, existing: set[str]) -> list[str]:
    """Baseline that ignores the issue: the most often changed files."""
    names = git(worktree, "log", "-n200", "--format=", "--name-only").splitlines()
    counts = Counter(name for name in names if name in existing)
    return [name for name, _ in sorted(counts.items(), key=lambda x: (-x[1], x[0]))]


def evaluate_case(repo: Path, case: dict[str, Any], runs: int) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="oss-plan-case-") as temporary:
        worktree = Path(temporary) / "repo"
        git(repo, "worktree", "add", "--quiet", "--detach", str(worktree), case["base_commit"])
        try:
            existing = set(git(worktree, "ls-files").splitlines())
            baseline = common_files(worktree, existing)
            issue = f"Issue #{case['issue']}: {case['title']}\n{case.get('body') or ''}"
            timings = []
            for _ in range(runs):
                prep = OSSPreparation(worktree)
                prep._create_branch = lambda _branch: None  # type: ignore[method-assign]
                started = time.perf_counter()
                draft = prep.plan(issue)
                timings.append((time.perf_counter() - started) * 1_000)
        finally:
            git(repo, "worktree", "remove", "--force", str(worktree))
    return {
        "project": case["project"],
        "issue": case["issue"],
        "pr": case["pr"],
        "split": case["split"],
        "truth": case["files"],
        "findable": sorted(existing.intersection(case["files"])),
        "ranked": [item.path for item in draft.relevant_files],
        "baseline": baseline[: max(CUTOFFS)],
        "project_files": len(existing),
        "latency_ms": [round(value, 1) for value in timings],
    }


def run_project(
    cases: list[dict[str, Any]], repos_dir: Path, clone: bool, runs: int
) -> list[dict[str, Any]]:
    commits = {case["base_commit"] for case in cases}
    repo = prepare_repo(cases[0]["project"], commits, repos_dir, clone)
    return [evaluate_case(repo, case, runs) for case in cases]


def score(rows: list[dict[str, Any]], key: str, cutoff: int) -> dict[str, Any]:
    """Recall is over files that existed, since a new file cannot be ranked."""
    hits = [len(set(row[key][:cutoff]) & set(row["findable"])) for row in rows]
    findable = [len(row["findable"]) for row in rows]
    ranks = [
        next((i for i, path in enumerate(row[key][:cutoff], 1) if path in row["findable"]), 0)
        for row in rows
    ]
    ceiling = sum(min(cutoff, count) for count in findable)
    return {
        "hits": sum(hits),
        "findable_files": sum(findable),
        "ceiling_hits": ceiling,
        "micro_recall": sum(hits) / sum(findable),
        "share_of_ceiling": sum(hits) / ceiling,
        "macro_recall": statistics.mean(h / f for h, f in zip(hits, findable, strict=True)),
        "cases_with_a_hit": sum(bool(h) for h in hits),
        "mrr": statistics.mean(1 / rank if rank else 0.0 for rank in ranks),
    }


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    first = [row["latency_ms"][0] for row in rows]
    summary: dict[str, Any] = {
        "cases": len(rows),
        "median_latency_ms": round(statistics.median(first), 1),
        "max_latency_ms": max(first),
    }
    for cutoff in CUTOFFS:
        summary[f"plan_at_{cutoff}"] = score(rows, "ranked", cutoff)
        summary[f"baseline_at_{cutoff}"] = score(rows, "baseline", cutoff)
    return summary


def show(name: str, summary: dict[str, Any]) -> None:
    print(f"{name} ({summary['cases']} cases, median {summary['median_latency_ms']:.0f} ms)")
    for cutoff in CUTOFFS:
        for key in ("plan", "baseline"):
            result = summary[f"{key}_at_{cutoff}"]
            print(
                f"  {key:8} @{cutoff:<2} hits {result['hits']}/{result['findable_files']} "
                f"(ceiling {result['ceiling_hits']})  macro recall "
                f"{result['macro_recall']:.1%}  any {result['cases_with_a_hit']}/"
                f"{summary['cases']}  mrr {result['mrr']:.3f}"
            )


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--repos-dir", required=True, type=Path)
    parser.add_argument("--clone", action="store_true", help="Clone missing projects")
    parser.add_argument("--cases", type=Path, default=Path("benchmarks/cases.json"))
    parser.add_argument("--split", choices=("development", "holdout"))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--repeat", type=int, default=1, help="Timed runs per case")
    parser.add_argument(
        "--jobs", type=int, default=1,
        help="Projects to run at once; use 1 when latency matters",
    )
    args = parser.parse_args()
    cases = json.loads(args.cases.read_text(encoding="utf-8"))
    if args.split:
        cases = [case for case in cases if case["split"] == args.split]
    if not cases:
        parser.error("no cases selected")

    projects = list(dict.fromkeys(case["project"] for case in cases))

    grouped = [[case for case in cases if case["project"] == p] for p in projects]
    with ProcessPoolExecutor(max_workers=args.jobs) as executor:
        results = executor.map(
            run_project, grouped, repeat(args.repos_dir.resolve()),
            repeat(args.clone), repeat(args.repeat),
        )
        rows = [row for result in results for row in result]

    report: dict[str, Any] = {
        "cases_sha256": hashlib.sha256(
            args.cases.read_bytes().replace(b"\r\n", b"\n")
        ).hexdigest(),
        "jobs": args.jobs,
        "splits": {},
        "projects": {},
    }
    for project in projects:
        report["projects"][project] = summarize([r for r in rows if r["project"] == project])
        show(project, report["projects"][project])
    for split in sorted({row["split"] for row in rows}):
        report["splits"][split] = summarize([r for r in rows if r["split"] == split])
        show(split.upper(), report["splits"][split])
    report["rows"] = rows
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
