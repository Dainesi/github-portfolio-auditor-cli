"""GitHub repository auditor (CLI).

Audits the public repositories of a GitHub profile against portfolio best
practices (README, description, topics and license), scores each one from 0 to
100 and writes a Markdown report. The process can act as a CI quality gate
through ``--min-score``.

Usage:
    python src/auditor.py USERNAME
    python src/auditor.py USERNAME --output audit.md --include-forks --min-score 80

Exit codes:
    0  audit finished (and the average score met ``--min-score``)
    1  the average score is below ``--min-score`` (quality gate failed)
    2  the audit could not run (unknown user, rate limit, network error)
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import quote

import httpx

API_BASE_URL = "https://api.github.com"
PER_PAGE = 100
MAX_PAGES = 50                 # safety cap: 5,000 repositories
REQUEST_TIMEOUT_SECONDS = 15.0
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")

# Scoring matrix (weights add up to 100).
README_POINTS = 35
DESCRIPTION_POINTS = 25
TOPICS_POINTS = 20
LICENSE_POINTS = 20
MIN_DESCRIPTION_LENGTH = 15
MIN_TOPICS = 2
APPROVED_MIN_SCORE = 80

ISSUE_README = "README.md missing"
ISSUE_DESCRIPTION = "Description missing or too short"
ISSUE_TOPICS = "Fewer than 2 topics configured"
ISSUE_LICENSE = "LICENSE file not detected"


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #
class AuditError(RuntimeError):
    """Base error for failures that prevent the audit from completing."""


class UserNotFoundError(AuditError):
    """The GitHub user does not exist."""


class RateLimitError(AuditError):
    """The GitHub API rate limit was exceeded."""


# --------------------------------------------------------------------------- #
# GitHub API client
# --------------------------------------------------------------------------- #
def build_client(token: str | None = None) -> httpx.Client:
    """Create an HTTP client configured for the GitHub REST API.

    GitHub requires a ``User-Agent`` header and recommends the
    ``application/vnd.github+json`` media type. Unauthenticated requests are
    limited to 60 per hour per IP, authenticated ones to 5,000 per hour.

    Args:
        token: Optional personal access token. When omitted, the
            ``GITHUB_TOKEN`` environment variable is used if it is set.
    """
    token = token or os.getenv("GITHUB_TOKEN")
    headers = {
        "User-Agent": "github-repo-auditor-cli",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return httpx.Client(base_url=API_BASE_URL, headers=headers, timeout=REQUEST_TIMEOUT_SECONDS)


def _is_rate_limited(response: httpx.Response) -> bool:
    """Helper that tells whether a response means the rate limit was hit."""
    if response.status_code == 429:
        return True
    return response.status_code == 403 and response.headers.get("X-RateLimit-Remaining") == "0"


def _rate_limit_error(response: httpx.Response) -> RateLimitError:
    """Helper that builds a descriptive rate limit error."""
    message = "GitHub API rate limit exceeded."
    reset = response.headers.get("X-RateLimit-Reset")
    if reset and reset.isdigit():
        reset_at = datetime.fromtimestamp(int(reset), tz=timezone.utc)
        message += f" It resets at {reset_at:%Y-%m-%d %H:%M} UTC."
    message += " Set GITHUB_TOKEN to raise the limit from 60 to 5,000 requests per hour."
    return RateLimitError(message)


def _get(client: httpx.Client, url: str, **kwargs) -> httpx.Response:
    """Helper that performs a GET and converts network failures to ``AuditError``."""
    try:
        return client.get(url, **kwargs)
    except httpx.TimeoutException as exc:
        raise AuditError(f"Request to GitHub timed out: {url}") from exc
    except httpx.RequestError as exc:
        raise AuditError(f"Network error while contacting GitHub: {exc}") from exc


def fetch_repositories(
    client: httpx.Client, username: str, include_forks: bool = False
) -> list[dict]:
    """Fetch the public repositories of a user, following pagination.

    Args:
        client: Client created by :func:`build_client`.
        username: GitHub login.
        include_forks: Keep forked repositories when ``True``.

    Returns:
        A list of repository dictionaries as returned by the GitHub API,
        most recently updated first.

    Raises:
        UserNotFoundError: If the user does not exist (HTTP 404).
        RateLimitError: If the API rate limit was exceeded.
        AuditError: For any other failure.
    """
    repositories: list[dict] = []

    for page in range(1, MAX_PAGES + 1):
        response = _get(
            client,
            f"/users/{quote(username, safe='')}/repos",
            params={"per_page": PER_PAGE, "sort": "updated", "page": page},
        )

        if response.status_code == 404:
            raise UserNotFoundError(f"GitHub user '{username}' was not found.")
        if _is_rate_limited(response):
            raise _rate_limit_error(response)
        if response.status_code != 200:
            raise AuditError(f"Unexpected GitHub response while listing repositories: HTTP {response.status_code}")

        batch = response.json()
        repositories.extend(batch)
        if len(batch) < PER_PAGE:
            break

    if not include_forks:
        repositories = [repo for repo in repositories if not repo.get("fork", False)]
    return repositories


def check_readme_exists(client: httpx.Client, username: str, repo_name: str) -> bool:
    """Tell whether a repository has a README.

    The repository listing does not include this information, so a cheap
    request to the ``/readme`` endpoint is used: 200 means the file exists and
    404 means it does not.

    Raises:
        RateLimitError: If the API rate limit was exceeded.
        AuditError: For any unexpected response.
    """
    url = f"/repos/{quote(username, safe='')}/{quote(repo_name, safe='')}/readme"
    response = _get(client, url)

    if response.status_code == 200:
        return True
    if response.status_code == 404:
        return False
    if _is_rate_limited(response):
        raise _rate_limit_error(response)
    raise AuditError(f"Unexpected response checking README of '{repo_name}': HTTP {response.status_code}")


# --------------------------------------------------------------------------- #
# Scoring
# --------------------------------------------------------------------------- #
def score_repository(repo: dict, readme_exists: bool) -> tuple[int, list[str]]:
    """Score a repository from 0 to 100 and list its pending issues.

    Criteria:
        README (35 pts), description with 15+ characters (25 pts),
        at least 2 topics (20 pts) and a detected license (20 pts).

    Args:
        repo: Repository JSON from the GitHub API.
        readme_exists: Result of :func:`check_readme_exists`.

    Returns:
        A ``(score, issues)`` tuple.
    """
    score = 0
    issues: list[str] = []

    if readme_exists:
        score += README_POINTS
    else:
        issues.append(ISSUE_README)

    description = repo.get("description")
    if description and len(description.strip()) >= MIN_DESCRIPTION_LENGTH:
        score += DESCRIPTION_POINTS
    else:
        issues.append(ISSUE_DESCRIPTION)

    if len(repo.get("topics") or []) >= MIN_TOPICS:
        score += TOPICS_POINTS
    else:
        issues.append(ISSUE_TOPICS)

    if repo.get("license") is not None:
        score += LICENSE_POINTS
    else:
        issues.append(ISSUE_LICENSE)

    return score, issues


def status_for(score: int) -> str:
    """Return ``"Approved"`` for scores of 80 or more, else ``"Attention"``."""
    return "Approved" if score >= APPROVED_MIN_SCORE else "Attention"


def audit_repository(client: httpx.Client, username: str, repo: dict) -> dict:
    """Audit a single repository.

    Returns:
        A dictionary with ``name``, ``score``, ``status`` and ``issues``.
    """
    readme_exists = check_readme_exists(client, username, repo["name"])
    score, issues = score_repository(repo, readme_exists)
    return {"name": repo["name"], "score": score, "status": status_for(score), "issues": issues}


def average_score(audits: list[dict]) -> float:
    """Return the mean score of the audits, or ``0.0`` when there are none."""
    if not audits:
        return 0.0
    return sum(audit["score"] for audit in audits) / len(audits)


# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #
def generate_markdown_report(
    username: str, audits: list[dict], audit_date: date | None = None
) -> str:
    """Build the Markdown report.

    Repositories are listed from the lowest to the highest score, so the ones
    needing the most attention come first.

    Args:
        username: Audited profile.
        audits: Results of :func:`audit_repository`.
        audit_date: Date shown in the header (defaults to today).
    """
    audit_date = audit_date or date.today()
    ordered = sorted(audits, key=lambda audit: (audit["score"], audit["name"]))

    lines = [
        f"# GitHub Portfolio Audit Report — @{username}",
        "",
        f"- **Audit Date:** {audit_date.isoformat()}",
        f"- **Repositories Analyzed:** {len(audits)}",
        f"- **Overall Average Score:** {average_score(audits):.1f}/100",
        "",
        "| Repository | Score | Status | Issues Found |",
        "| :--- | :---: | :---: | :--- |",
    ]
    for audit in ordered:
        issues = "; ".join(audit["issues"]) if audit["issues"] else "No issues"
        lines.append(f"| `{audit['name']}` | {audit['score']}/100 | {audit['status']} | {issues} |")

    if not audits:
        lines += ["", "_No repositories to analyze for this profile._"]

    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _username_type(value: str) -> str:
    """Argparse type that validates the GitHub login format."""
    if not USERNAME_PATTERN.match(value):
        raise argparse.ArgumentTypeError(f"'{value}' is not a valid GitHub username")
    return value


def _min_score_type(value: str) -> int:
    """Argparse type that accepts integers between 0 and 100."""
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"'{value}' is not an integer") from exc
    if not 0 <= number <= 100:
        raise argparse.ArgumentTypeError("must be between 0 and 100")
    return number


def build_parser() -> argparse.ArgumentParser:
    """Create the command line parser."""
    parser = argparse.ArgumentParser(
        prog="auditor",
        description="Audit the public repositories of a GitHub profile.",
    )
    parser.add_argument("username", type=_username_type, help="public GitHub profile to audit")
    parser.add_argument("--output", type=Path, default=Path("report.md"), help="Markdown report path (default: report.md)")
    parser.add_argument("--include-forks", action="store_true", help="also audit forked repositories")
    parser.add_argument(
        "--min-score",
        type=_min_score_type,
        default=0,
        help="exit with code 1 if the average score is below this value (quality gate)",
    )
    return parser


def run_audit(client: httpx.Client, username: str, include_forks: bool) -> list[dict]:
    """Fetch and audit every repository of a user, printing progress."""
    repositories = fetch_repositories(client, username, include_forks)
    audits: list[dict] = []
    total = len(repositories)

    for index, repo in enumerate(repositories, start=1):
        audit = audit_repository(client, username, repo)
        audits.append(audit)
        print(f"[{index}/{total}] {audit['name']:<40} {audit['score']:>3}/100  {audit['status']}")
    return audits


def main(argv: list[str] | None = None) -> int:
    """Command line entry point.

    Returns:
        The process exit code (see the module docstring).
    """
    args = build_parser().parse_args(argv)

    try:
        with build_client() as client:
            audits = run_audit(client, args.username, args.include_forks)
    except AuditError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    report = generate_markdown_report(args.username, audits)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(report, encoding="utf-8")

    average = average_score(audits)
    print(f"\nRepositories analyzed: {len(audits)} | Average score: {average:.1f}/100")
    print(f"Report written to {args.output}")

    if average < args.min_score:
        print(f"Quality gate failed: average {average:.1f} is below the minimum {args.min_score}.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
