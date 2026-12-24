import subprocess
from pathlib import Path

import pytest

from agent_cli.oss.repo_map import RepositoryMapper
from agent_cli.oss.retrieval import file_kind, query_terms, rank_files, tokenize
from agent_cli.workspace import project_files


def write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def ranked(root: Path, issue: str, **options) -> list[str]:
    return [item.path for item in rank_files(root, issue, **options)]


def git(root: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.com", *arguments],
        cwd=root, check=True, capture_output=True,
    )


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        ("src/app.py", "source"), ("lib/latest.js", "source"),
        ("tests/helpers.py", "test"), ("src/url.test.ts", "test"),
        ("pkg/url_test.go", "test"), ("test_a.py", "test"),
        ("docs/guide.md", "docs"), ("pyproject.toml", "config"),
        ("CHANGES.rst", None), ("docs/changelog.md", None), ("package-lock.json", None),
        ("logo.png", None),
    ],
)
def test_file_kinds(path: str, kind: str | None) -> None:
    assert file_kind(path) == kind


def test_identifiers_split_and_word_endings_fold() -> None:
    assert set(tokenize("parseHTTPUrl max_redirects")) == {
        "pars", "http", "url", "parsehttpurl", "max", "redirect", "max_redirects",
    }
    assert set(tokenize("decoding decodes decoded")) == {"decod"}


def test_query_ignores_template_text_and_prefers_the_title() -> None:
    query = query_terms("Issue #5: Gzip fails\n<!-- secretword -->\nExpected behavior: stream")
    assert query["gzip"] > query["stream"]
    assert not {"secretword", "expected", "behavior", "issue"} & set(query)


def test_terms_match_whole_words_only(tmp_path: Path) -> None:
    write(tmp_path, {"a.py": "x = 'support transport'\n", "b.py": "port = 1\n"})
    assert ranked(tmp_path, "wrong port") == ["b.py"]


def test_long_files_do_not_win_by_length(tmp_path: Path) -> None:
    filler = "".join(f"value_{n} = {n}\n" for n in range(3_000))
    write(tmp_path, {
        "big.py": filler + "cookie = 1\n",
        "cookies.py": "def parse_cookie():\n    pass\n",
    })
    assert ranked(tmp_path, "Cookie parsing is wrong")[0] == "cookies.py"


def test_docs_and_config_can_be_found(tmp_path: Path) -> None:
    write(tmp_path, {
        "docs/proxies.md": "# Proxies\nUse a SOCKS proxy.\n",
        "mkdocs.yml": "nav:\n  - proxies.md\n",
        "client.py": "class Client:\n    pass\n",
    })
    assert set(ranked(tmp_path, "Document SOCKS proxies")) == {"docs/proxies.md", "mkdocs.yml"}


def test_files_named_in_a_traceback_rank_first(tmp_path: Path) -> None:
    write(tmp_path, {
        "pkg/_deep.py": "x = 1\n",
        "pkg/client.py": "def send_request(): 'fails to send request'\n",
    })
    issue = 'send request fails\nFile "C:\\venv\\site-packages\\pkg\\_deep.py", line 3'
    result = rank_files(tmp_path, issue)
    assert result[0].path == "pkg/_deep.py"
    assert result[0].reason == "Named in the issue"


def test_tests_are_linked_to_matching_source(tmp_path: Path) -> None:
    write(tmp_path, {
        "src/decoder.py": "def gzip(): pass\n",
        "tests/test_decoder.py": "import unittest\n",
        "tests/test_other.py": "import unittest\n",
    })
    assert ranked(tmp_path, "gzip broken") == ["src/decoder.py", "tests/test_decoder.py"]


def test_history_links_files_that_change_together(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q")
    for number in range(3):
        write(tmp_path, {
            "gzip.py": f"def gzip(): return {number}\n", "wiring.py": f"x = {number}\n",
        })
        git(tmp_path, "add", ".")
        git(tmp_path, "commit", "-qm", "change")
    result = {item.path: item.reason for item in rank_files(tmp_path, "gzip broken")}
    assert result["wiring.py"] == "Often changes together with gzip.py"


def test_unreadable_files_are_left_out(tmp_path: Path) -> None:
    write(tmp_path, {"a.py": "gzip = 1\n", "b.py": "gzip = 2\n"})
    assert ranked(tmp_path, "gzip", can_read=lambda path: path.name != "a.py") == ["b.py"]


def test_files_beyond_the_map_limit_are_searchable(tmp_path: Path) -> None:
    write(tmp_path, {f"src/m{number:04}.py": "" for number in range(2_005)})
    write(tmp_path, {"src/zlast.py": "def rare_decoder(): pass\n"})
    assert RepositoryMapper(tmp_path).map().files_not_indexed == 6
    assert ranked(tmp_path, "rare decoder")[0] == "src/zlast.py"


def test_no_match_and_empty_project(tmp_path: Path) -> None:
    assert ranked(tmp_path, "gzip") == []
    write(tmp_path, {"a.py": "x = 1\n"})
    assert ranked(tmp_path, "gzip") == []


@pytest.mark.parametrize("repository", [True, False])
def test_dependency_folders_are_never_listed(tmp_path: Path, repository: bool) -> None:
    write(tmp_path, {
        "src/app.py": "", "node_modules/x/index.js": "", "sub/node_modules/y.js": "",
        "caf\u00e9.py": "", "ignored.py": "",
    })
    expected = ["caf\u00e9.py", "ignored.py", "src/app.py"]
    if repository:
        git(tmp_path, "init", "-q")
        write(tmp_path, {".gitignore": "ignored.py\n"})
        expected = [".gitignore", "caf\u00e9.py", "src/app.py"]
    assert project_files(tmp_path) == expected
