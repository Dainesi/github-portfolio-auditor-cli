"""Tests for the GitHub auditor. The GitHub API is simulated with httpx.MockTransport."""

from datetime import date

import httpx
import pytest

from src import auditor
from src.auditor import (
    AuditError,
    RateLimitError,
    UserNotFoundError,
    audit_repository,
    check_readme_exists,
    fetch_repositories,
    generate_markdown_report,
    score_repository,
)


# ------------------------------- helpers ---------------------------------- #
def make_repo(name="repo", fork=False, description="A sufficiently long description", topics=("a", "b"), license_="MIT"):
    return {
        "name": name,
        "fork": fork,
        "description": description,
        "topics": list(topics),
        "license": {"spdx_id": license_} if license_ else None,
    }


def client_for(handler) -> httpx.Client:
    return httpx.Client(base_url="https://api.github.com", transport=httpx.MockTransport(handler))


# ------------------------------ build_client ------------------------------ #
def test_client_sends_required_headers_without_token(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    client = auditor.build_client()
    assert client.headers["User-Agent"]
    assert client.headers["Accept"] == "application/vnd.github+json"
    assert "Authorization" not in client.headers


def test_client_uses_token_from_environment(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "secret123")
    assert auditor.build_client().headers["Authorization"] == "Bearer secret123"


def test_explicit_token_wins_over_environment(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "from-env")
    assert auditor.build_client("explicit").headers["Authorization"] == "Bearer explicit"


# --------------------------- fetch_repositories --------------------------- #
def test_fetch_filters_forks_by_default():
    repos = [make_repo("own"), make_repo("forked", fork=True)]
    client = client_for(lambda req: httpx.Response(200, json=repos))
    assert [r["name"] for r in fetch_repositories(client, "octocat")] == ["own"]


def test_fetch_includes_forks_when_requested():
    repos = [make_repo("own"), make_repo("forked", fork=True)]
    client = client_for(lambda req: httpx.Response(200, json=repos))
    assert len(fetch_repositories(client, "octocat", include_forks=True)) == 2


def test_fetch_follows_pagination_and_sends_expected_query():
    requests = []

    def handler(request):
        requests.append(request)
        page = int(request.url.params["page"])
        count = 100 if page == 1 else 5
        return httpx.Response(200, json=[make_repo(f"r{page}-{i}") for i in range(count)])

    repos = fetch_repositories(client_for(handler), "octocat")
    assert len(repos) == 105
    assert len(requests) == 2
    params = requests[0].url.params
    assert params["per_page"] == "100" and params["sort"] == "updated"
    assert requests[0].url.path == "/users/octocat/repos"


def test_fetch_stops_after_exactly_full_last_page():
    def handler(request):
        page = int(request.url.params["page"])
        return httpx.Response(200, json=[make_repo(f"r{i}") for i in range(100)] if page == 1 else [])

    assert len(fetch_repositories(client_for(handler), "octocat")) == 100


def test_fetch_empty_profile():
    client = client_for(lambda req: httpx.Response(200, json=[]))
    assert fetch_repositories(client, "octocat") == []


def test_fetch_unknown_user_raises():
    client = client_for(lambda req: httpx.Response(404, json={"message": "Not Found"}))
    with pytest.raises(UserNotFoundError, match="ghost"):
        fetch_repositories(client, "ghost")


def test_fetch_rate_limit_raises_with_reset_and_token_hint():
    headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1800000000"}
    client = client_for(lambda req: httpx.Response(403, headers=headers))
    with pytest.raises(RateLimitError, match="GITHUB_TOKEN") as info:
        fetch_repositories(client, "octocat")
    assert "UTC" in str(info.value)


def test_fetch_403_without_rate_limit_is_a_generic_error():
    headers = {"X-RateLimit-Remaining": "42"}
    client = client_for(lambda req: httpx.Response(403, headers=headers))
    with pytest.raises(AuditError) as info:
        fetch_repositories(client, "octocat")
    assert not isinstance(info.value, RateLimitError)


def test_fetch_429_is_rate_limit():
    client = client_for(lambda req: httpx.Response(429))
    with pytest.raises(RateLimitError):
        fetch_repositories(client, "octocat")


def test_fetch_server_error_raises():
    client = client_for(lambda req: httpx.Response(500))
    with pytest.raises(AuditError, match="HTTP 500"):
        fetch_repositories(client, "octocat")


@pytest.mark.parametrize("exc", [httpx.ConnectError("down"), httpx.ReadTimeout("slow")])
def test_fetch_network_failures_become_audit_error(exc):
    def handler(request):
        raise exc

    with pytest.raises(AuditError):
        fetch_repositories(client_for(handler), "octocat")


# --------------------------- check_readme_exists -------------------------- #
@pytest.mark.parametrize("status, expected", [(200, True), (404, False)])
def test_readme_status_mapping(status, expected):
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(status)

    assert check_readme_exists(client_for(handler), "octocat", "hello") is expected
    assert seen == ["/repos/octocat/hello/readme"]


def test_readme_rate_limit_and_unexpected_status():
    limited = client_for(lambda r: httpx.Response(403, headers={"X-RateLimit-Remaining": "0"}))
    with pytest.raises(RateLimitError):
        check_readme_exists(limited, "o", "r")
    broken = client_for(lambda r: httpx.Response(500))
    with pytest.raises(AuditError):
        check_readme_exists(broken, "o", "r")


def test_readme_repo_name_is_url_encoded():
    seen = []

    def handler(request):
        seen.append(request.url.raw_path.decode())
        return httpx.Response(200)

    check_readme_exists(client_for(handler), "octocat", "we ird/name")
    assert seen == ["/repos/octocat/we%20ird%2Fname/readme"]


# ----------------------------- score_repository --------------------------- #
def test_perfect_repository_scores_100():
    assert score_repository(make_repo(), readme_exists=True) == (100, [])


def test_worst_repository_scores_zero_with_all_issues():
    repo = make_repo(description=None, topics=(), license_=None)
    score, issues = score_repository(repo, readme_exists=False)
    assert score == 0
    assert issues == [
        auditor.ISSUE_README, auditor.ISSUE_DESCRIPTION, auditor.ISSUE_TOPICS, auditor.ISSUE_LICENSE,
    ]


@pytest.mark.parametrize(
    "readme, repo_kwargs, expected",
    [
        (False, {}, 65),
        (True, {"description": None}, 75),
        (True, {"topics": ("only-one",)}, 80),
        (True, {"license_": None}, 80),
    ],
)
def test_each_criterion_weight(readme, repo_kwargs, expected):
    assert score_repository(make_repo(**repo_kwargs), readme)[0] == expected


@pytest.mark.parametrize(
    "description, ok",
    [
        ("x" * 15, True),
        ("x" * 14, False),
        ("   " + "x" * 14 + "   ", False),   # whitespace does not count
        ("", False),
        (None, False),
    ],
)
def test_description_boundary(description, ok):
    score, issues = score_repository(make_repo(description=description), True)
    assert (auditor.ISSUE_DESCRIPTION not in issues) is ok


def test_missing_topics_key_counts_as_no_topics():
    repo = make_repo()
    del repo["topics"]
    assert auditor.ISSUE_TOPICS in score_repository(repo, True)[1]


def test_status_threshold():
    assert auditor.status_for(100) == "Approved"
    assert auditor.status_for(80) == "Approved"
    assert auditor.status_for(79) == "Attention"
    assert auditor.status_for(45) == "Attention"


def test_audit_repository_combines_readme_lookup_and_score():
    client = client_for(lambda r: httpx.Response(404))
    audit = audit_repository(client, "octocat", make_repo("old", license_=None))
    assert audit == {
        "name": "old", "score": 45, "status": "Attention",
        "issues": [auditor.ISSUE_README, auditor.ISSUE_LICENSE],
    }


def test_average_score():
    assert auditor.average_score([]) == 0.0
    assert auditor.average_score([{"score": 100}, {"score": 45}]) == 72.5


# --------------------------------- report --------------------------------- #
def test_report_structure_and_order():
    audits = [
        {"name": "good", "score": 100, "status": "Approved", "issues": []},
        {"name": "old", "score": 45, "status": "Attention", "issues": ["README.md missing", "LICENSE file not detected"]},
    ]
    report = generate_markdown_report("octocat", audits, date(2026, 11, 28))
    assert report.startswith("# GitHub Portfolio Audit Report — @octocat")
    assert "- **Audit Date:** 2026-11-28" in report
    assert "- **Repositories Analyzed:** 2" in report
    assert "- **Overall Average Score:** 72.5/100" in report
    assert "| Repository | Score | Status | Issues Found |" in report
    assert "| `good` | 100/100 | Approved | No issues |" in report
    assert "| `old` | 45/100 | Attention | README.md missing; LICENSE file not detected |" in report
    assert report.index("`old`") < report.index("`good`")  # worst first


def test_report_for_empty_profile():
    report = generate_markdown_report("octocat", [], date(2026, 1, 1))
    assert "Repositories Analyzed:** 0" in report
    assert "No repositories to analyze" in report


# ----------------------------------- CLI ---------------------------------- #
@pytest.fixture
def fake_github(monkeypatch):
    """Simulate a profile with one perfect repo and one poor repo."""
    repos = [make_repo("good"), make_repo("poor", description=None, topics=(), license_=None)]

    def handler(request):
        path = request.url.path
        if path == "/users/ghost/repos":
            return httpx.Response(404)
        if path.endswith("/repos"):
            return httpx.Response(200, json=repos)
        return httpx.Response(200 if "/good/" in path else 404)

    monkeypatch.setattr(auditor, "build_client", lambda token=None: client_for(handler))


def test_cli_writes_report_and_succeeds(fake_github, tmp_path, capsys):
    output = tmp_path / "out" / "audit.md"
    assert auditor.main(["octocat", "--output", str(output)]) == 0
    assert "| `poor` | 0/100 | Attention |" in output.read_text(encoding="utf-8")
    console = capsys.readouterr().out
    assert "[1/2]" in console and "Average score: 50.0/100" in console


def test_cli_quality_gate_fails_below_min_score(fake_github, tmp_path, capsys):
    code = auditor.main(["octocat", "--output", str(tmp_path / "r.md"), "--min-score", "60"])
    assert code == 1
    assert "Quality gate failed" in capsys.readouterr().err


def test_cli_quality_gate_passes_at_threshold(fake_github, tmp_path):
    assert auditor.main(["octocat", "--output", str(tmp_path / "r.md"), "--min-score", "50"]) == 0


def test_cli_unknown_user_exits_with_2(fake_github, tmp_path, capsys):
    assert auditor.main(["ghost", "--output", str(tmp_path / "r.md")]) == 2
    assert "not found" in capsys.readouterr().err
    assert not (tmp_path / "r.md").exists()


def test_cli_include_forks_flag(monkeypatch, tmp_path):
    repos = [make_repo("own"), make_repo("forked", fork=True)]

    def handler(request):
        return httpx.Response(200, json=repos) if request.url.path.endswith("/repos") else httpx.Response(200)

    monkeypatch.setattr(auditor, "build_client", lambda token=None: client_for(handler))
    out = tmp_path / "r.md"
    auditor.main(["octocat", "--output", str(out)])
    assert "forked" not in out.read_text(encoding="utf-8")
    auditor.main(["octocat", "--output", str(out), "--include-forks"])
    assert "forked" in out.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "argv",
    [[], ["bad user!"], ["-bad"], ["ok", "--min-score", "abc"], ["ok", "--min-score", "101"], ["ok", "--min-score", "-1"]],
)
def test_cli_rejects_invalid_arguments(argv):
    with pytest.raises(SystemExit) as info:
        auditor.build_parser().parse_args(argv)
    assert info.value.code == 2


def test_cli_defaults():
    args = auditor.build_parser().parse_args(["octocat"])
    assert args.output.name == "report.md" and args.include_forks is False and args.min_score == 0
