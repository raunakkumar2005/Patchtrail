"""Rank project files by how likely an issue's fix is to change them.

Every text file (source, tests, docs, and config) is scored on one BM25F scale
over three fields: its path, the names it defines, and its text. The best
matches then lend part of their score to their tests and to files that usually
change in the same commits.
"""

import math
import re
import subprocess
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Literal

from agent_cli.workspace import project_files

FileKind = Literal["source", "test", "docs", "config"]
MAX_FILES = 20_000
TERMS_REASON = "Matches the issue's most distinctive terms"
MAX_FILE_BYTES = 400_000
MAX_QUERY_TERMS = 60
HISTORY_COMMITS = 300
MAX_COMMIT_FILES = 20

SOURCE_SUFFIXES = {
    ".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts",
    ".go", ".rs", ".java", ".kt", ".rb", ".php", ".c", ".h", ".cc", ".cpp", ".hpp",
    ".cs", ".swift", ".scala", ".sh", ".vue", ".svelte",
}
DOC_SUFFIXES = {".md", ".mdx", ".rst", ".txt", ".adoc"}
CONFIG_SUFFIXES = {".toml", ".cfg", ".ini", ".json", ".yml", ".yaml"}
_GENERATED = re.compile(
    r"(?:^|/)(?:package-lock\.json|pnpm-lock\.yaml|[^/]*\.lock|[^/]*\.min\.js|"
    r"[^/]*\.snap)$",
    re.IGNORECASE,
)
# Changelogs mention every past change, so they match any issue.
_CHANGELOG = re.compile(
    r"(?:^|/)(?:changes|changelog|history|news|release[-_]?notes)(?:\.\w+)?$",
    re.IGNORECASE,
)
_TEST_PATH = re.compile(
    r"(?:^|/)(?:tests?|__tests__|spec)/|(?:^|/)test[_-][^/]*$|"
    r"[._-](?:test|spec|test-d)\.\w+$|(?:^|/)[^/]*_test\.\w+$",
    re.IGNORECASE,
)
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:_+[A-Za-z0-9]+)*")
_CAMEL = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")
_DEFINITION = re.compile(
    r"^[ \t]*(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?(?:async\s+)?"
    r"(?:def|class|function\s*\*?|interface|type|enum|func|fn)\s+([A-Za-z_$][\w$]*)"
    r"|^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)",
    re.MULTILINE,
)
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_URL = re.compile(r"https?://\S+")
_CODE = re.compile(r"`([^`\n]+)`|\b(\w+(?:[._]\w+)+|[a-z]+[A-Z]\w*)\b")
_PATH_MENTION = re.compile(r"[\w.@-]+(?:[/\\][\w.@-]+)*\.\w{1,4}\b")
_STOP_WORDS = frozenset(
    """a about above after again all also am an and any are as at be because been
    before being but by can cannot could did do does doing done don each either else
    etc for from get gets getting give go going got had has have having he her here
    his how i if in instead into is isn it its just like ll look looks make makes me
    might more most much must my need needs no nor not now of off on once one only or
    other our out over own per please probably rather re really same see seem seems
    she should since so some still such sure than that the their them then there these
    they thing things think this those though through to too try trying two under
    until up us use used uses using ve very want wants was way we well were what when
    where whether which while who why will with within without won would yes yet you
    your
    actual actually additional behavior behaviour bug checklist context currently
    describe description environment example expected feature following happen
    happens info information issue latest minimal platform problem question
    reproduce reproducible reproduction request result results screenshot
    screenshots solution step steps suggestion version work works""".split()
)


@dataclass(frozen=True)
class RankingWeights:
    """Chosen on the benchmark's development projects only.

    Results change little around these values, and the single best combination
    did not carry over between projects, so prefer them to a fresh optimum.
    """

    path: float = 3.0
    definitions: float = 2.0
    text: float = 1.0
    path_norm: float = 0.3
    definitions_norm: float = 0.5
    text_norm: float = 0.6
    saturation: float = 2.0
    title: float = 5.0
    code: float = 1.5
    kinds: dict[str, float] = field(
        default_factory=lambda: {
            "source": 1.0, "test": 0.7, "docs": 0.6, "config": 0.4,
        }
    )
    path_mention: float = 1.0
    linked_test: float = 0.3
    co_change: float = 0.15
    activity: float = 0.3
    seeds: int = 3


DEFAULT_WEIGHTS = RankingWeights()


@dataclass(frozen=True)
class RankedFile:
    path: str
    kind: FileKind
    score: float
    reason: str
    matches: list[str]
    definitions: list[str]


@dataclass
class _Document:
    path: str
    kind: FileKind
    text: str
    definitions: list[str]
    fields: tuple[Counter[str], Counter[str], Counter[str]]


def file_kind(path: str) -> FileKind | None:
    """Classify a project path; None means it is not worth ranking."""
    if _GENERATED.search(path) or _CHANGELOG.search(path):
        return None
    suffix = PurePosixPath(path).suffix.casefold()
    if suffix in SOURCE_SUFFIXES:
        return "test" if _TEST_PATH.search(path) else "source"
    if suffix in DOC_SUFFIXES:
        return "docs"
    return "config" if suffix in CONFIG_SUFFIXES else None


@lru_cache(maxsize=200_000)
def _terms_of(word: str) -> tuple[str, ...]:
    """A word's own form plus its camelCase and snake_case parts."""
    parts = [
        part.casefold() for piece in word.split("_") for part in _CAMEL.findall(piece)
    ]
    whole = word.casefold()
    terms = [_stem(part) for part in parts if len(part) > 1]
    if len(parts) > 1:
        terms.append(whole)
    return tuple(term for term in terms if term not in _STOP_WORDS)


def _stem(word: str) -> str:
    """Fold common English endings so `decoding` and `decodes` meet."""
    if word in _STOP_WORDS:
        return word
    for ending in ("ing", "ed", "es", "s"):
        if word.endswith(ending) and len(word) - len(ending) >= 3:
            if ending == "s" and word.endswith("ss"):
                break
            word = word[: -len(ending)]
            break
    return word[:-1] if len(word) > 4 and word.endswith("e") else word


def tokenize(text: str) -> Counter[str]:
    counts: Counter[str] = Counter()
    for word, number in Counter(_WORD.findall(text)).items():
        for term in _terms_of(word):
            counts[term] += number
    return counts


def query_terms(issue: str, weights: RankingWeights = DEFAULT_WEIGHTS) -> dict[str, float]:
    """Weigh issue terms: the title and code identifiers say the most."""
    issue = _URL.sub(" ", _COMMENT.sub(" ", issue))
    title, _, body = issue.partition("\n")
    result: Counter[str] = Counter()
    for term, count in tokenize(body).items():
        result[term] += 1 + math.log(count)
    for match in _CODE.finditer(issue):
        for term in tokenize(match[1] or match[2]):
            result[term] = max(result[term], weights.code)
    for term in tokenize(re.sub(r"^Issue #\d+:", "", title)):
        result[term] += weights.title
    return dict(result)


def rank_files(
    root: Path,
    issue: str,
    *,
    can_read: Callable[[Path], bool] = lambda _path: True,
    weights: RankingWeights = DEFAULT_WEIGHTS,
    limit: int = 10,
) -> list[RankedFile]:
    documents = _load(root, can_read)
    return rank_documents(documents, issue, _commit_groups(root), weights, limit)


def rank_documents(
    documents: list[_Document],
    issue: str,
    commits: list[set[str]],
    weights: RankingWeights = DEFAULT_WEIGHTS,
    limit: int = 10,
) -> list[RankedFile]:
    if not documents:
        return []
    query = query_terms(issue, weights)
    idf = _inverse_frequency(documents, query)
    # Long reports contain incidental words; keep the most telling ones.
    kept = sorted(query, key=lambda term: (-query[term] * idf[term], term))
    query = {term: query[term] for term in kept[:MAX_QUERY_TERMS]}

    averages = [
        sum(sum(document.fields[index].values()) for document in documents)
        / len(documents) or 1.0
        for index in range(3)
    ]
    field_weights = (weights.path, weights.definitions, weights.text)
    norms = (weights.path_norm, weights.definitions_norm, weights.text_norm)
    mentions = _mentioned_paths(issue)
    changes = Counter(path for group in commits for path in group)
    busiest = math.log1p(max(changes.values(), default=1))
    best_possible = sum(
        value * idf[term] * (weights.saturation + 1) for term, value in query.items()
    )
    scores: dict[str, float] = {}
    reasons: dict[str, str] = {}
    for document in documents:
        scale = [
            weight / (1 - norm + norm * sum(counts.values()) / average)
            for weight, norm, counts, average in zip(
                field_weights, norms, document.fields, averages, strict=True
            )
        ]
        score = 0.0
        for term, value in query.items():
            frequency = sum(
                counts[term] * factor
                for counts, factor in zip(document.fields, scale, strict=True)
            )
            if frequency:
                score += value * idf[term] * (
                    frequency * (weights.saturation + 1) / (weights.saturation + frequency)
                )
        score *= weights.kinds[document.kind]
        score *= 1 + weights.activity * math.log1p(changes[document.path]) / busiest
        if _is_mentioned(document.path, mentions):
            score += weights.path_mention * best_possible * 0.25
            reasons[document.path] = "Named in the issue"
        if score > 0:
            scores[document.path] = score
            reasons.setdefault(document.path, TERMS_REASON)

    _add_related(documents, commits, scores, reasons, weights)
    by_path = {document.path: document for document in documents}
    ordered = sorted(scores, key=lambda path: (-scores[path], path))[:limit]
    return [
        RankedFile(
            path=path,
            kind=by_path[path].kind,
            score=round(scores[path], 3),
            reason=reasons[path],
            matches=_matching_lines(by_path[path].text, query, idf),
            definitions=by_path[path].definitions[:8],
        )
        for path in ordered
    ]


def _inverse_frequency(
    documents: list[_Document], query: dict[str, float]
) -> dict[str, float]:
    frequency = {
        term: sum(any(term in counts for counts in d.fields) for d in documents)
        for term in query
    }
    return {
        term: math.log(1 + (len(documents) - count + 0.5) / (count + 0.5))
        for term, count in frequency.items()
    }


def _mentioned_paths(issue: str) -> list[str]:
    text = _URL.sub(" ", issue).replace("\\", "/")
    return [match.lstrip("./").casefold() for match in _PATH_MENTION.findall(text)]


def _is_mentioned(path: str, mentions: list[str]) -> bool:
    path = path.casefold()
    # Traceback paths are absolute, so accept a suffix match in either direction.
    return any(
        f"/{path}".endswith(f"/{mention}")
        or ("/" in path and f"/{mention}".endswith(f"/{path}"))
        for mention in mentions
    )


def _add_related(
    documents: list[_Document],
    commits: list[set[str]],
    scores: dict[str, float],
    reasons: dict[str, str],
    weights: RankingWeights,
) -> None:
    kinds = {document.path: document.kind for document in documents}
    sources = [path for path in scores if kinds[path] == "source"]
    seeds = sorted(sources, key=lambda path: (-scores[path], path))[: weights.seeds]
    added: Counter[str] = Counter()
    strongest: dict[str, tuple[float, str]] = {}

    def lend(path: str, amount: float, reason: str) -> None:
        added[path] += amount
        if amount > strongest.get(path, (0.0, ""))[0]:
            strongest[path] = (amount, reason)

    for seed in seeds:
        stem = _subject(seed)
        for path, kind in kinds.items():
            if kind == "test" and stem and _subject(path) == stem:
                lend(path, weights.linked_test * scores[seed], f"Likely test for {seed}")
        together = Counter(
            path for group in commits if seed in group for path in group if path in kinds
        )
        total = together.pop(seed, 0)
        for path, count in together.items():
            share = count / (total + 3)
            lend(
                path, weights.co_change * scores[seed] * share,
                f"Often changes together with {seed}",
            )
    for path, amount in added.items():
        if path not in scores or amount > scores[path]:
            reasons[path] = strongest[path][1]
        scores[path] = scores.get(path, 0.0) + amount


def _subject(path: str) -> str:
    """The name a file and its test share: `_urls.py`, `test_urls.py` -> `urls`."""
    pure = PurePosixPath(path.casefold())
    name = pure.name.split(".", 1)[0]
    if name in {"index", "mod", "__init__"}:
        name = pure.parent.name
    name = re.sub(r"^(?:test|spec)[_-]|[_-](?:test|spec)$", "", name)
    return "" if name in {"test", "tests", "src", "main", "utils"} else name.strip("_-")


def _matching_lines(
    text: str, query: dict[str, float], idf: dict[str, float], limit: int = 3
) -> list[str]:
    scored: list[tuple[float, int, str]] = []
    for number, line in enumerate(text.splitlines()[:5_000]):
        if stripped := line.strip():
            value = sum(query[t] * idf[t] for t in tokenize(stripped[:400]) if t in query)
            if value:
                scored.append((-value, number, stripped[:160]))
    return list(dict.fromkeys(line for _, _, line in sorted(scored)))[:limit]


def _load(root: Path, can_read: Callable[[Path], bool]) -> list[_Document]:
    documents: list[_Document] = []
    for relative in project_files(root):
        kind = file_kind(relative)
        if kind is None:
            continue
        path = root / relative
        if not can_read(path):
            continue
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                continue
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        documents.append(make_document(relative, kind, text))
        if len(documents) >= MAX_FILES:
            break
    return documents


def make_document(path: str, kind: FileKind, text: str) -> _Document:
    definitions = (
        list(dict.fromkeys(a or b for a, b in _DEFINITION.findall(text)))
        if kind in {"source", "test"}
        else [line.lstrip("# ") for line in text.splitlines() if line.startswith("#")]
        if kind == "docs"
        else []
    )
    return _Document(
        path, kind, text, definitions,
        (tokenize(path.replace("/", " ")), tokenize(" ".join(definitions)), tokenize(text)),
    )


def _commit_groups(root: Path) -> list[set[str]]:
    """Files changed together, ignoring sweeping commits that link everything."""
    try:
        output = subprocess.run(
            ["git", "log", f"-n{HISTORY_COMMITS}", "--no-merges", "--format=%x00",
             "--name-only", "--relative"],
            cwd=root, check=True, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=20,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    groups = [set(block.split("\n")) - {""} for block in output.split("\0")]
    return [group for group in groups if 1 < len(group) <= MAX_COMMIT_FILES]
