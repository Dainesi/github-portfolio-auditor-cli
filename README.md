# 04 - GitHub Repository Auditor (CLI)

A command line tool that audits the public repositories of a GitHub profile against
portfolio best practices (documentation, description, topics and licensing) and
produces a Markdown report ready for review. It can also act as a **quality gate**
in scripts and CI/CD pipelines.

**Stack:** Python 3.10+, `argparse`, HTTPX, GitHub REST API.

> Run it against your own profile before recruiters do: it points out exactly which
> repositories lack a description, a license or topics.

## Project structure

```
04_github_repo_auditor_cli/
├── src/auditor.py      # REST client, scoring engine, report generator and CLI
├── tests/              # pytest suite (GitHub API simulated, no internet needed)
├── .env.example
├── Makefile
└── requirements.txt
```

## Quick start

```bash
make install
make audit USER=your-github-login      # writes audit_your-github-login.md
make test
```

Without `make`:

```bash
python -m venv venv && source venv/bin/activate
pip install -r requirements-dev.txt
python src/auditor.py your-github-login --output audit.md
```

## Usage

```
python src/auditor.py USERNAME [--output PATH] [--include-forks] [--min-score N]
```

| Argument         | Description                                                                         |
| :--------------- | :---------------------------------------------------------------------------------- |
| `username`       | Public GitHub profile to audit (validated against GitHub's login format).           |
| `--output`       | Markdown report path. Default: `report.md`. Parent folders are created if needed.   |
| `--include-forks`| Also audit forked repositories (ignored by default).                                |
| `--min-score N`  | Exit with code `1` if the average score is below `N` (0 to 100). Default: `0`.      |

**Exit codes**

| Code | Meaning                                                                  |
| :--- | :----------------------------------------------------------------------- |
| 0    | Audit finished and the quality gate (if any) passed.                     |
| 1    | Average score below `--min-score`.                                       |
| 2    | The audit could not run: unknown user, rate limit or network error.      |

CI example:

```bash
python src/auditor.py my-login --min-score 80 || echo "Portfolio below the quality bar"
```

## Authentication and rate limits

Unauthenticated requests are limited to **60 per hour per IP**. Auditing a profile costs
about one request per repository (the README check) plus one per 100 repositories, so
larger profiles need a token. Export a personal access token and the limit rises to
**5,000 per hour**:

```bash
export GITHUB_TOKEN=your-token
```

The tool sends the `User-Agent` and `Accept: application/vnd.github+json` headers GitHub
requires. A `404` becomes "user not found", and a `403` with `X-RateLimit-Remaining: 0`
(or a `429`) becomes a clear rate limit message including the reset time.

## Scoring matrix

Each repository receives 0 to 100 points:

| Criterion     | Points | Rule                                                           | Issue reported                      |
| :------------ | :----: | :------------------------------------------------------------- | :---------------------------------- |
| README        |   35   | `/repos/{user}/{repo}/readme` returns 200                      | `README.md missing`                 |
| Description   |   25   | at least 15 characters after trimming whitespace               | `Description missing or too short`  |
| Topics        |   20   | at least 2 topics                                              | `Fewer than 2 topics configured`    |
| License       |   20   | the repository has a detected license                          | `LICENSE file not detected`         |

Status is **Approved** for 80 points or more and **Attention** below that. The report lists
repositories from the lowest to the highest score, so what needs work comes first.

The repository listing already includes `description`, `topics` and `license`. Only the
README needs an extra request per repository, which keeps network cost low.

## Sample report

```markdown
# GitHub Portfolio Audit Report — @octocat

- **Audit Date:** 2026-11-28
- **Repositories Analyzed:** 6
- **Overall Average Score:** 43.3/100

| Repository | Score | Status | Issues Found |
| :--- | :---: | :---: | :--- |
| `test-repo1` | 0/100 | Attention | README.md missing; Description missing or too short; Fewer than 2 topics configured; LICENSE file not detected |
| `Hello-World` | 60/100 | Attention | Fewer than 2 topics configured; LICENSE file not detected |
| `git-consortium` | 80/100 | Approved | Fewer than 2 topics configured |
```

## Testing

```bash
make test
```

The suite simulates the GitHub API with `httpx.MockTransport`, so it needs no internet
access or token. It covers authentication headers, pagination, fork filtering, every
HTTP error path, URL encoding, every scoring boundary, the report format and the CLI
(including exit codes and argument validation).

## Portfolio checklist

1. Run `python src/auditor.py your-login --output audit_profile.md` and capture the console
   output and the generated report.
2. Fix every issue the tool reports in your Project 1, 2 and 3 repositories until each
   one scores 100/100.
3. Pin the four repositories on your GitHub profile and update the links in your resume.
