import json
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import httpx


ClaimStatus = Literal["unclaimed", "possibly_claimed", "open_pr"]


@dataclass(frozen=True)
class ClaimEvidence:
    kind: str
    strength: Literal["strong", "weak"]
    actor: str
    created_at: str
    url: str
    number: int | None = None
    snippet: str = ""
    age_days: int | None = None


@dataclass(frozen=True)
class IssueScore:
    clarity: int
    size: int
    maintainer: int
    freshness: int
    total: float
    reasons: list[str]


@dataclass(frozen=True)
class RankedIssue:
    number: int
    title: str
    url: str
    labels: list[str]
    assignees: list[str]
    comments: int
    updated_at: str
    score: IssueScore
    claim_status: ClaimStatus = "unclaimed"
    claim_evidence: list[ClaimEvidence] = field(default_factory=list)


@dataclass(frozen=True)
class IssueSearchResult:
    owner: str
    repository: str
    issues: list[RankedIssue]
    rate_limit_remaining: int | None
    rate_limit_reset: str | None
    from_cache: bool
    stale: bool

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


class IssueFinder:
    def __init__(
        self,
        project_root: Path,
        *,
        token: str | None = None,
        timeout: float = 12.0,
    ) -> None:
        self.project_root = project_root.resolve()
        self.token = token if token is not None else os.getenv("GITHUB_TOKEN")
        self.timeout = timeout
        self.cache_path = self.project_root / ".agent" / "github-issues.json"

    def search(self, owner: str, repository: str) -> IssueSearchResult:
        owner = owner.strip()
        repository = repository.strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner):
            raise ValueError("GitHub owner must contain only letters, digits, dots, underscores, or hyphens.")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", repository):
            raise ValueError("GitHub repository must contain only letters, digits, dots, underscores, or hyphens.")
        key = f"{owner}/{repository}"
        cache = self._read_cache()
        headers = {"Accept": "application/vnd.github+json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        entry = cache.get(key)
        if isinstance(entry, dict) and isinstance(entry.get("etag"), str):
            headers["If-None-Match"] = entry["etag"]

        url = f"https://api.github.com/repos/{owner}/{repository}/issues"
        params = {
            "state": "open",
            "per_page": 100,
            "sort": "updated",
            "direction": "desc",
        }
        try:
            response = httpx.get(
                url,
                params=params,
                headers=headers,
                timeout=self.timeout,
                follow_redirects=True,
            )
        except httpx.HTTPError as exc:
            return self._cached_result(key, owner, repository, 0, None, True, exc)

        remaining = self._header_int(response, "x-ratelimit-remaining")
        reset_epoch = self._header_int(response, "x-ratelimit-reset")
        reset = (
            datetime.fromtimestamp(reset_epoch, timezone.utc).isoformat()
            if reset_epoch is not None
            else None
        )
        if response.status_code == 304:
            if isinstance(entry, dict) and isinstance(entry.get("issues"), list):
                result = self._result_from_dict(
                    owner,
                    repository,
                    entry,
                    remaining,
                    reset,
                    True,
                )
                return result
        if response.status_code >= 400:
            return self._cached_result(
                key,
                owner,
                repository,
                remaining,
                reset,
                True,
                RuntimeError(f"GitHub API returned HTTP {response.status_code}: {response.text[:300]}"),
            )
        try:
            payload = response.json()
        except json.JSONDecodeError as exc:
            return self._cached_result(
                key,
                owner,
                repository,
                remaining,
                reset,
                True,
                exc,
            )
        if not isinstance(payload, list):
            return self._cached_result(
                key,
                owner,
                repository,
                remaining,
                reset,
                True,
                RuntimeError("GitHub issues response was not a JSON list."),
            )

        ranked = self._rank(payload)
        cache_entry = cache.get(key)
        timeline_cache = (
            cache_entry.get("timelines", {})
            if isinstance(cache_entry, dict)
            and isinstance(cache_entry.get("timelines"), dict)
            else {}
        )
        ranked = self._add_claim_status(
            owner,
            repository,
            ranked,
            headers,
            remaining,
            timeline_cache,
            top_n=20,
        )
        result = IssueSearchResult(
            owner=owner,
            repository=repository,
            issues=ranked,
            rate_limit_remaining=remaining,
            rate_limit_reset=reset,
            from_cache=False,
            stale=False,
        )
        cache[key] = {
            "etag": response.headers.get("etag"),
            "issues": [asdict(issue) for issue in ranked],
            "remaining": remaining,
            "reset": reset,
            "timelines": timeline_cache,
        }
        self._write_cache(cache)
        return result

    def _add_claim_status(
        self,
        owner: str,
        repository: str,
        issues: list[RankedIssue],
        headers: dict[str, str],
        remaining: int | None,
        timeline_cache: dict[str, object],
        *,
        top_n: int,
    ) -> list[RankedIssue]:
        enriched: list[RankedIssue] = []
        for issue in issues[:top_n]:
            cached = timeline_cache.get(str(issue.number))
            if isinstance(cached, list):
                events = cached
            else:
                events = self._fetch_timeline(
                    owner,
                    repository,
                    issue.number,
                    headers,
                )
                if events is not None:
                    timeline_cache[str(issue.number)] = events
            evidence = self._claim_evidence(events or [])
            status: ClaimStatus = "unclaimed"
            if any(item.kind == "cross_referenced_pr_open" for item in evidence):
                status = "open_pr"
            elif evidence:
                status = "possibly_claimed"
            enriched.append(
                RankedIssue(
                    number=issue.number,
                    title=issue.title,
                    url=issue.url,
                    labels=issue.labels,
                    assignees=issue.assignees,
                    comments=issue.comments,
                    updated_at=issue.updated_at,
                    score=issue.score,
                    claim_status=status,
                    claim_evidence=evidence,
                )
            )
        enriched.extend(issues[top_n:])
        return enriched

    def _fetch_timeline(
        self,
        owner: str,
        repository: str,
        issue_number: int,
        headers: dict[str, str],
    ) -> list[dict[str, object]] | None:
        events: list[dict[str, object]] = []
        page = 1
        while page <= 10:
            try:
                response = httpx.get(
                    f"https://api.github.com/repos/{owner}/{repository}/issues/"
                    f"{issue_number}/timeline",
                    params={"per_page": 100, "page": page},
                    headers={**headers, "Accept": "application/vnd.github+json"},
                    timeout=self.timeout,
                    follow_redirects=True,
                )
            except httpx.HTTPError:
                return None
            if response.status_code >= 400:
                return None
            try:
                payload = response.json()
            except json.JSONDecodeError:
                return None
            if not isinstance(payload, list):
                return None
            events.extend(item for item in payload if isinstance(item, dict))
            if len(payload) < 100:
                break
            page += 1
        return events

    @staticmethod
    def _claim_evidence(
        events: list[dict[str, object]],
    ) -> list[ClaimEvidence]:
        evidence: list[ClaimEvidence] = []
        now = datetime.now(timezone.utc)
        for event in events:
            event_name = str(event.get("event") or "")
            created_at = str(event.get("created_at") or "")
            actor = ""
            actor_data = event.get("actor")
            if isinstance(actor_data, dict):
                actor = str(actor_data.get("login") or "")

            if event_name == "cross-referenced":
                source = event.get("source")
                if not isinstance(source, dict):
                    continue
                source_issue = source.get("issue")
                if not isinstance(source_issue, dict):
                    continue
                pr = source_issue.get("pull_request")
                if not isinstance(pr, dict):
                    continue
                state = str(source_issue.get("state") or "")
                is_open = state.casefold() == "open"
                evidence.append(
                    ClaimEvidence(
                        kind=(
                            "cross_referenced_pr_open"
                            if is_open
                            else "cross_referenced_pr_closed"
                        ),
                        strength="strong",
                        actor=actor,
                        created_at=created_at,
                        url=str(source_issue.get("html_url") or ""),
                        number=(
                            int(source_issue["number"])
                            if isinstance(source_issue.get("number"), int)
                            else None
                        ),
                        snippet=str(source_issue.get("title") or "")[:160],
                    )
                )
            elif event_name == "assigned":
                assignee = event.get("assignee")
                if not isinstance(assignee, dict):
                    continue
                evidence.append(
                    ClaimEvidence(
                        kind="assigned",
                        strength="strong",
                        actor=str(assignee.get("login") or actor),
                        created_at=created_at,
                        url=str(event.get("url") or ""),
                    )
                )
            elif event_name == "commented":
                body = str(event.get("body") or "")
                match = re.search(
                    r"\b(?:i(?:['’]ll| will)|can|i can)\s+(?:take|work on|pick up)"
                    r"(?:\s+this)?\b",
                    body,
                    re.IGNORECASE,
                )
                if match is None:
                    continue
                age_days: int | None = None
                try:
                    timestamp = datetime.fromisoformat(
                        created_at.replace("Z", "+00:00")
                    )
                    age_days = max(0, (now - timestamp).days)
                except (TypeError, ValueError):
                    pass
                evidence.append(
                    ClaimEvidence(
                        kind="take_comment",
                        strength="weak",
                        actor=actor,
                        created_at=created_at,
                        url=str(event.get("html_url") or ""),
                        snippet=body[max(0, match.start() - 40):match.end() + 80][:160],
                        age_days=age_days,
                    )
                )
        return evidence

    def _rank(self, payload: list[object]) -> list[RankedIssue]:
        ranked: list[RankedIssue] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            if "pull_request" in item:
                continue
            if item.get("assignees"):
                continue
            labels = [
                label.get("name", "")
                for label in item.get("labels", [])
                if isinstance(label, dict) and isinstance(label.get("name"), str)
            ]
            label_text = " ".join(labels).casefold()
            if not (
                "good first issue" in label_text
                or "good-first-issue" in label_text
                or "help wanted" in label_text
            ):
                continue
            if any(
                phrase in label_text
                for phrase in ("discuss", "needs discussion", "blocked", "wontfix")
            ):
                continue

            title = str(item.get("title", "")).strip()
            body = str(item.get("body") or "")
            comments = int(item.get("comments") or 0)
            updated_at = str(item.get("updated_at") or "")
            freshness = self._freshness(updated_at)
            clarity = self._clarity(title, body)
            size = self._estimated_size(title, body)
            maintainer = self._maintainer_signal(comments, freshness)
            reasons = []
            if clarity >= 20:
                reasons.append("clear title and reproduction steps")
            if size >= 15:
                reasons.append("small or localized scope")
            if maintainer >= 15:
                reasons.append("active maintainer discussion")
            if freshness >= 10:
                reasons.append("recently updated")
            total = clarity + size + maintainer + freshness
            ranked.append(
                RankedIssue(
                    number=int(item["number"]),
                    title=title,
                    url=str(item.get("html_url") or ""),
                    labels=labels,
                    assignees=[
                        str(entry.get("login"))
                        for entry in item.get("assignees", [])
                        if isinstance(entry, dict) and entry.get("login")
                    ],
                    comments=comments,
                    updated_at=updated_at,
                    score=IssueScore(
                        clarity=clarity,
                        size=size,
                        maintainer=maintainer,
                        freshness=freshness,
                        total=total,
                        reasons=reasons,
                    ),
                )
            )
        return sorted(ranked, key=lambda issue: (-issue.score.total, issue.number))

    @staticmethod
    def _clarity(title: str, body: str) -> int:
        score = 0
        if len(title) >= 20:
            score += 5
        lower = body.casefold()
        if "steps to reproduce" in lower or "reproduction" in lower:
            score += 8
        if "expected" in lower:
            score += 4
        if "actual" in lower:
            score += 3
        if "```" in body or "traceback" in lower:
            score += 5
        return min(score, 25)

    @staticmethod
    def _estimated_size(title: str, body: str) -> int:
        text = f"{title}\n{body}".casefold()
        if any(term in text for term in ("rewrite", "migration", "major refactor", "breaking")):
            return 5
        if any(term in text for term in ("small", "typo", "documentation", "doc ", "test")):
            return 20
        if len(body) < 1_500:
            return 15
        return 10

    @staticmethod
    def _maintainer_signal(comments: int, freshness: int) -> int:
        if comments == 0:
            return 5
        if comments <= 4:
            return 15
        if comments <= 10:
            return 12
        return 8

    @staticmethod
    def _freshness(updated_at: str) -> int:
        try:
            updated = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
            days = max(0, (datetime.now(timezone.utc) - updated).days)
        except (TypeError, ValueError):
            return 0
        if days <= 7:
            return 15
        if days <= 30:
            return 12
        if days <= 90:
            return 8
        if days <= 180:
            return 4
        return 0

    @staticmethod
    def _header_int(response: httpx.Response, name: str) -> int | None:
        value = response.headers.get(name)
        try:
            return int(value) if value is not None else None
        except ValueError:
            return None

    def _read_cache(self) -> dict[str, object]:
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _write_cache(self, cache: dict[str, object]) -> None:
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.cache_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(cache, indent=2) + "\n", encoding="utf-8")
            temporary.replace(self.cache_path)
        except OSError:
            pass

    def _cached_result(
        self,
        key: str,
        owner: str,
        repository: str,
        remaining: int | None,
        reset: str | None,
        stale: bool,
        error: BaseException,
    ) -> IssueSearchResult:
        entry = self._read_cache().get(key)
        if isinstance(entry, dict) and isinstance(entry.get("issues"), list):
            return self._result_from_dict(
                owner,
                repository,
                entry,
                remaining,
                reset,
                stale,
            )
        raise RuntimeError(str(error)) from error

    def _result_from_dict(
        self,
        owner: str,
        repository: str,
        entry: dict[str, object],
        remaining: int | None,
        reset: str | None,
        stale: bool,
    ) -> IssueSearchResult:
        issues: list[RankedIssue] = []
        for item in entry["issues"]:
            if not isinstance(item, dict):
                continue
            try:
                score_data = item["score"]
                issue_score = IssueScore(**score_data)
                evidence_data = item.get("claim_evidence", [])
                evidence = [
                    ClaimEvidence(**entry)
                    for entry in evidence_data
                    if isinstance(entry, dict)
                ]
                payload_item = {
                    **item,
                    "score": issue_score,
                    "claim_status": item.get("claim_status", "unclaimed"),
                    "claim_evidence": evidence,
                }
                issues.append(RankedIssue(**payload_item))
            except (KeyError, TypeError):
                continue
        return IssueSearchResult(
            owner=owner,
            repository=repository,
            issues=issues,
            rate_limit_remaining=remaining if remaining is not None else entry.get("remaining"),
            rate_limit_reset=reset or entry.get("reset"),
            from_cache=True,
            stale=stale,
        )
