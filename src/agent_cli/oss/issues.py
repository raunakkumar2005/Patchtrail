import json
import os
import re
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import httpx

from agent_cli.workspace import ensure_agent_directory


ClaimStatus = Literal["unclaimed", "possibly_claimed", "open_pr", "unknown"]
API_ROOT = "https://api.github.com"
PAGE_SIZE = 100
MAX_LABEL_PAGES = 5
MAX_ISSUE_PAGES = 3
MAX_LABELS = 5
SEARCH_CACHE_SECONDS = 10 * 60
CLAIM_CACHE_SECONDS = 6 * 60 * 60
# Keep some quota for the user's next request.
RESERVED_REQUESTS = 5
_BEGINNER_LABEL = re.compile(
    r"\b(?:good first|help wanted|first[- ]timers?|beginner|newcomer|"
    r"up for grabs|easy|starter)\b"
)


class GitHubError(RuntimeError):
    """Raised when GitHub data could not be fetched."""


def is_beginner_label(name: str) -> bool:
    return _BEGINNER_LABEL.search(re.sub(r"[-_:/]+", " ", name.casefold())) is not None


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
    claim_status: ClaimStatus = "unknown"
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
    notice: str = ""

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
        # One reused connection, with retried connects: a search makes many small
        # requests, and one dropped connection should not end it.
        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout, connect=5.0),
            transport=httpx.HTTPTransport(retries=3),
            follow_redirects=True,
        )
        self.cache_path = self.project_root / ".agent" / "github-issues.json"
        self._remaining: int | None = None
        self._reset: str | None = None

    def search(self, owner: str, repository: str) -> IssueSearchResult:
        owner = owner.strip()
        repository = repository.strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner):
            raise ValueError("GitHub owner must contain only letters, digits, dots, underscores, or hyphens.")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", repository):
            raise ValueError("GitHub repository must contain only letters, digits, dots, underscores, or hyphens.")
        key = f"{owner}/{repository}"
        cache = self._read_cache()
        entry = cache.get(key)
        if not isinstance(entry, dict) or not isinstance(entry.get("issues"), list):
            entry = None
        if entry is not None and self._age(entry) < SEARCH_CACHE_SECONDS:
            return self._result_from_dict(owner, repository, entry, stale=False)

        try:
            labels = self._beginner_labels(owner, repository)
            payload, complete = self._labelled_issues(owner, repository, labels)
        except GitHubError as exc:
            if entry is None:
                raise
            return self._result_from_dict(
                owner, repository, entry, stale=True,
                notice=f"Showing saved results because the refresh failed: {exc}",
            )

        notice = ""
        if not labels:
            notice = "This repository has no beginner-friendly labels."
        elif not complete:
            notice = "This repository has more labelled issues than were checked."
        elif not payload:
            notice = f"No open issues carry these labels: {', '.join(labels)}."
        claims = entry.get("claims") if entry is not None else None
        claims = claims if isinstance(claims, dict) else {}
        ranked = self._add_claim_status(
            owner,
            repository,
            self._rank(payload),
            claims,
            top_n=20 if self.token else 10,
        )
        result = IssueSearchResult(
            owner=owner,
            repository=repository,
            issues=ranked,
            rate_limit_remaining=self._remaining,
            rate_limit_reset=self._reset,
            from_cache=False,
            stale=False,
            notice=notice,
        )
        cache[key] = {
            "fetched_at": time.time(),
            "issues": [asdict(issue) for issue in ranked],
            "remaining": self._remaining,
            "reset": self._reset,
            "notice": notice,
            "claims": claims,
        }
        self._write_cache(cache)
        return result

    def fetch_issue(self, owner: str, repository: str, number: int) -> tuple[str, str]:
        """Return the title and body of one issue."""
        payload = self._get(f"/repos/{owner}/{repository}/issues/{number}")
        if not isinstance(payload, dict) or not payload.get("title"):
            raise GitHubError("GitHub returned an unexpected issue response.")
        if "pull_request" in payload:
            raise GitHubError("that number is a pull request, not an issue.")
        return str(payload["title"]).strip(), str(payload.get("body") or "").strip()

    def _get(self, path: str, **params: object) -> object:
        headers = {"Accept": "application/vnd.github+json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            response = self._client.get(
                f"{API_ROOT}{path}", params=params, headers=headers
            )
        except httpx.HTTPError as exc:
            detail = str(exc) or type(exc).__name__
            raise GitHubError(f"could not reach GitHub ({detail}).") from exc
        remaining = self._header_int(response, "x-ratelimit-remaining")
        if remaining is not None:
            self._remaining = remaining
        reset_epoch = self._header_int(response, "x-ratelimit-reset")
        if reset_epoch is not None:
            self._reset = datetime.fromtimestamp(
                reset_epoch, timezone.utc
            ).isoformat()
        if response.status_code in {403, 429} and self._remaining == 0:
            hint = "" if self.token else " Set GITHUB_TOKEN for a higher limit."
            raise GitHubError(
                f"GitHub's rate limit is used up until {self._reset}.{hint}"
            )
        if response.status_code == 404:
            raise GitHubError("GitHub returned HTTP 404: not found, or it is private.")
        if response.status_code >= 400:
            raise GitHubError(
                f"GitHub returned HTTP {response.status_code}: {response.text[:300]}"
            )
        try:
            return response.json()
        except ValueError as exc:
            raise GitHubError("GitHub returned invalid JSON.") from exc

    def _get_pages(
        self, path: str, max_pages: int, **params: object
    ) -> tuple[list[dict[str, object]], bool]:
        """Collect list pages; the flag says whether the last page was reached."""
        items: list[dict[str, object]] = []
        for page in range(1, max_pages + 1):
            payload = self._get(path, per_page=PAGE_SIZE, page=page, **params)
            if not isinstance(payload, list):
                raise GitHubError("GitHub returned an unexpected list response.")
            items.extend(item for item in payload if isinstance(item, dict))
            if len(payload) < PAGE_SIZE:
                return items, True
        return items, False

    def _beginner_labels(self, owner: str, repository: str) -> list[str]:
        labels, _ = self._get_pages(
            f"/repos/{owner}/{repository}/labels", MAX_LABEL_PAGES
        )
        names = [str(label.get("name") or "") for label in labels]
        matching = [name for name in names if is_beginner_label(name)]
        # Prefer the two conventional labels when a repository has many.
        matching.sort(
            key=lambda name: not re.search(r"good.first|help.wanted", name, re.I)
        )
        return matching[:MAX_LABELS]

    def _labelled_issues(
        self, owner: str, repository: str, labels: list[str]
    ) -> tuple[list[object], bool]:
        # GitHub treats several labels as "all of", so query them one at a time.
        found: dict[object, object] = {}
        complete = True
        for label in labels:
            items, reached_end = self._get_pages(
                f"/repos/{owner}/{repository}/issues",
                MAX_ISSUE_PAGES,
                state="open",
                labels=label,
                sort="updated",
                direction="desc",
            )
            complete = complete and reached_end
            found.update((item.get("number"), item) for item in items)
        return list(found.values()), complete

    def _add_claim_status(
        self,
        owner: str,
        repository: str,
        issues: list[RankedIssue],
        claims: dict[str, object],
        *,
        top_n: int,
    ) -> list[RankedIssue]:
        """Check the top issues; anything unchecked stays "unknown"."""
        enriched: list[RankedIssue] = []
        for issue in issues[:top_n]:
            evidence = self._cached_claims(claims.get(str(issue.number)), issue)
            if evidence is None:
                if self._remaining is not None and self._remaining <= RESERVED_REQUESTS:
                    enriched.append(issue)
                    continue
                try:
                    events, _ = self._get_pages(
                        f"/repos/{owner}/{repository}/issues/{issue.number}/timeline",
                        10,
                    )
                except GitHubError:
                    enriched.append(issue)
                    continue
                evidence = self._claim_evidence(events)
                claims[str(issue.number)] = {
                    "fetched_at": time.time(),
                    "updated_at": issue.updated_at,
                    "evidence": [asdict(item) for item in evidence],
                }
            status: ClaimStatus = "unclaimed"
            if any(item.kind == "cross_referenced_pr_open" for item in evidence):
                status = "open_pr"
            elif evidence:
                status = "possibly_claimed"
            enriched.append(
                replace(issue, claim_status=status, claim_evidence=evidence)
            )
        return enriched + issues[top_n:]

    @classmethod
    def _cached_claims(
        cls, entry: object, issue: RankedIssue
    ) -> list[ClaimEvidence] | None:
        if (
            not isinstance(entry, dict)
            or cls._age(entry) >= CLAIM_CACHE_SECONDS
            or entry.get("updated_at") != issue.updated_at
        ):
            return None
        try:
            return [ClaimEvidence(**item) for item in entry["evidence"]]
        except (KeyError, TypeError):
            return None

    @staticmethod
    def _age(entry: dict[str, object]) -> float:
        fetched_at = entry.get("fetched_at")
        if not isinstance(fetched_at, (int, float)):
            return float("inf")
        age = time.time() - fetched_at
        return age if age >= 0 else float("inf")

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
            if not any(is_beginner_label(label) for label in labels):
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
            ensure_agent_directory(self.project_root)
            temporary = self.cache_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(cache, indent=2) + "\n", encoding="utf-8")
            temporary.replace(self.cache_path)
        except OSError:
            pass

    def _result_from_dict(
        self,
        owner: str,
        repository: str,
        entry: dict[str, object],
        *,
        stale: bool,
        notice: str = "",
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
                    "claim_status": item.get("claim_status", "unknown"),
                    "claim_evidence": evidence,
                }
                issues.append(RankedIssue(**payload_item))
            except (KeyError, TypeError):
                continue
        return IssueSearchResult(
            owner=owner,
            repository=repository,
            issues=issues,
            rate_limit_remaining=(
                self._remaining if self._remaining is not None else entry.get("remaining")
            ),
            rate_limit_reset=self._reset or entry.get("reset"),
            from_cache=True,
            stale=stale,
            notice=notice or str(entry.get("notice") or ""),
        )
