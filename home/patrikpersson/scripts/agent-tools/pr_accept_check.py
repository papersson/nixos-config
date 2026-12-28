#!/usr/bin/env python3
"""Exact-head GitHub PR acceptance verifier (stdlib-only standalone CLI).

Ported and hardened from Hermes Agent's ``hermes_cli/kanban_pr_acceptance.py``.

Verifies that a GitHub pull request satisfies ALL repository-required status checks
on its exact current head commit SHA:
  1. Reads PR metadata + classic branch protection required checks via GraphQL.
  2. Paginates REST branch rulesets (``repos/{repo}/rules/branches/{branch}``) for
     ``required_status_checks`` rules.
  3. Fails closed if zero required checks are configured (unless extra contexts are
     explicitly required via ``--require-context``).
  4. Paginates exact-head check-runs (``filter=latest``) with strict ``total_count``
     completeness verification and exact-head legacy commit statuses.
  5. Refuses commit statuses when a required check pins a GitHub App ID
     (``unverifiable_app``) because GitHub's status API does not expose App IDs.
  6. Re-reads ``repos/{repo}/pulls/{number}`` AFTER all pagination completes to
     defeat TOCTOU head/base/state races (force-push, retarget, or close mid-check).

Exit codes:
  0  Accepted (all required checks succeeded on the exact verified head SHA).
  1  Blocked / pending / stale / unverifiable / missing required checks.
  2  Error (auth failure, gh/network/API error, incomplete pagination, bad CLI args).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote

EXIT_ACCEPTED = 0
EXIT_BLOCKED = 1
EXIT_ERROR = 2

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_PR_URL_RE = re.compile(
    r"^https://(?P<host>[A-Za-z0-9.-]+)/(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(?P<number>[1-9][0-9]*)/?$"
)
_PR_SHORTHAND_RE = re.compile(
    r"^(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(?P<number>[1-9][0-9]*)$"
)
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")

# All env vars from which `gh` may read credentials or host routing.
_GH_LOGIN_KEYS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "GH_HOST",
    "GH_CONFIG_DIR",
)

# Deterministic severity order when multiple required checks have non-success outcomes.
_OUTCOME_PRIORITY = (
    "stale",
    "unverifiable_app",
    "failure",
    "non_success",
    "missing",
    "pending",
    "success",
)

_BLOCKED_CLASSIFICATIONS = frozenset({
    "missing",
    "no_required_checks",
    "pending",
    "failure",
    "non_success",
    "unverifiable_app",
    "stale",
    "closed",
    "contract_mismatch",
})


class GateAuthError(RuntimeError):
    """GitHub refused the read (HTTP 401/403/404, null repository, or gh exit 4)."""


class GateInfraError(RuntimeError):
    """Transient/API/pagination/subprocess failure during acceptance collection."""


def parse_pr_target(
    target: Optional[str] = None,
    *,
    repo: Optional[str] = None,
    pr_number: Optional[int] = None,
    hostname: str = "github.com",
) -> tuple[str, int, str]:
    """Parse ``OWNER/REPO#N``, a full PR URL, or ``(--repo, --pr)`` into ``(repo, number, url)``."""
    if target:
        url_match = _PR_URL_RE.fullmatch(target.strip())
        if url_match:
            if url_match.group("host").lower() != hostname.lower():
                raise ValueError(
                    f"PR URL host {url_match.group('host')!r} does not match expected hostname {hostname!r}"
                )
            parsed_repo = url_match.group("repo")
            num = int(url_match.group("number"))
            return parsed_repo, num, f"https://{hostname}/{parsed_repo}/pull/{num}"
        short_match = _PR_SHORTHAND_RE.fullmatch(target.strip())
        if short_match:
            parsed_repo = short_match.group("repo")
            num = int(short_match.group("number"))
            return parsed_repo, num, f"https://{hostname}/{parsed_repo}/pull/{num}"
        raise ValueError(
            "Target must be OWNER/REPO#NUMBER or https://<hostname>/OWNER/REPO/pull/NUMBER"
        )
    if repo and pr_number is not None:
        if not _REPO_RE.fullmatch(repo.strip()):
            raise ValueError(f"Invalid --repo {repo!r}; expected OWNER/REPO")
        if pr_number < 1:
            raise ValueError("--pr must be a positive integer")
        clean_repo = repo.strip()
        return clean_repo, int(pr_number), f"https://{hostname}/{clean_repo}/pull/{int(pr_number)}"
    raise ValueError("Provide a PR target (OWNER/REPO#N or PR URL) or both --repo and --pr")


def parse_extra_context(spec: str) -> tuple[str, Optional[int]]:
    """Parse ``CONTEXT`` or ``CONTEXT:APP_ID`` into ``(context, app_id)``."""
    raw = spec.strip()
    if not raw:
        raise ValueError("--require-context cannot be empty")
    if ":" in raw:
        ctx, maybe_id = raw.rsplit(":", 1)
        if maybe_id.isdigit() or (maybe_id.startswith("-") and maybe_id[1:].isdigit()):
            if not ctx.strip():
                raise ValueError(f"Invalid --require-context {spec!r}: empty context name")
            return ctx.strip(), int(maybe_id)
    return raw, None


def validate_contract(contract: Optional[str], repo: str, pr_url: str) -> Optional[str]:
    """Verify PR matches an optional contract (``OWNER/REPO`` or exact PR URL). Returns detail on mismatch."""
    if not contract:
        return None
    clean = contract.strip().rstrip("/")
    if _PR_URL_RE.fullmatch(clean):
        if clean != pr_url.rstrip("/"):
            return f"PR URL {pr_url} does not match pinned contract {clean}"
        return None
    if _REPO_RE.fullmatch(clean):
        if clean != repo:
            return f"PR repository {repo} does not match contract repository {clean}"
        return None
    raise ValueError("Contract must be OWNER/REPO or an exact GitHub PR URL")


def build_gh_env(
    *,
    gh_config_dir: Optional[str] = None,
    gh_token_env: Optional[str] = None,
    base_env: Optional[dict[str, str]] = None,
) -> Optional[dict[str, str]]:
    """Construct isolated env for ``gh`` when explicit identity scoping is requested.

    Returns ``None`` (inherit ambient env) when neither ``gh_config_dir`` nor ``gh_token_env``
    is specified. When either is specified, scrubs all ambient GitHub/GHE credential vars
    first so the launcher's login cannot leak into the subprocess (Hermes #122689 / #134669).
    """
    if gh_config_dir is None and gh_token_env is None:
        return None
    src = dict(os.environ if base_env is None else base_env)
    env = {k: v for k, v in src.items() if k not in _GH_LOGIN_KEYS}
    if gh_token_env is not None:
        token = src.get(gh_token_env, "")
        if token:
            env["GH_TOKEN"] = token
        elif gh_config_dir is None:
            # Fail closed: do not fall through to ~/.config/gh/hosts.yml when the
            # explicitly requested token env var is absent/empty.
            env["GH_CONFIG_DIR"] = "/nonexistent/pr-accept-check-unauthenticated"
    if gh_config_dir is not None:
        env["GH_CONFIG_DIR"] = str(Path(gh_config_dir))
    return env


def gh_api(
    endpoint: str,
    *,
    query: Optional[str] = None,
    paginate: bool = False,
    hostname: str = "github.com",
    env: Optional[dict[str, str]] = None,
    timeout: int = 30,
) -> Any:
    """Invoke ``gh api`` strictly read-only (GET or GraphQL query) with safe error classification."""
    cmd = ["gh", "api", endpoint, "--hostname", hostname]
    if query is not None:
        cmd += ["-f", "query=" + query]
    if paginate:
        cmd += ["--paginate", "--slurp"]
    try:
        result = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=True,
            env=env,
        )
    except subprocess.CalledProcessError as exc:
        # Never persist/echo raw gh stderr (may carry host/credential metadata).
        denied = re.search(r"HTTP (40[134])", exc.stderr or "")
        clean_ep = endpoint.split("?")[0]
        if denied:
            raise GateAuthError(f"HTTP {denied.group(1)} on {clean_ep}") from None
        if exc.returncode == 4:
            raise GateAuthError(f"gh has no login for {clean_ep}") from None
        # `gh api graphql` exits 1 whenever GraphQL returns an `errors` array on stdout.
        if clean_ep == "graphql" and exc.stdout:
            try:
                gql_err_payload = json.loads(exc.stdout)
            except json.JSONDecodeError:
                gql_err_payload = None
            if isinstance(gql_err_payload, dict) and isinstance(gql_err_payload.get("errors"), list):
                errs = [e for e in gql_err_payload["errors"] if isinstance(e, dict)]
                err_types = {str(e.get("type") or "").upper() for e in errs}
                if err_types & {"FORBIDDEN", "UNAUTHORIZED"}:
                    raise GateAuthError("GraphQL refused access") from None
                if any(e.get("type") == "NOT_FOUND" and e.get("path") == ["repository"] for e in errs):
                    raise GateAuthError("HTTP 404 on graphql repository") from None
                if (
                    errs
                    and all(
                        e.get("type") == "NOT_FOUND" and e.get("path") == ["repository", "pullRequest"]
                        for e in errs
                    )
                    and isinstance(gql_err_payload.get("data"), dict)
                ):
                    return {"data": gql_err_payload["data"]}
        raise GateInfraError(f"gh api exited {exc.returncode} on {clean_ep}") from None
    except subprocess.TimeoutExpired:
        raise GateInfraError(f"gh api timed out after {timeout}s on {endpoint.split('?')[0]}") from None
    except OSError as exc:
        raise GateInfraError(f"failed to execute gh: {exc.strerror or type(exc).__name__}") from None

    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise GateInfraError(f"malformed JSON from gh api on {endpoint.split('?')[0]}: {exc.msg}") from None

    if isinstance(value, dict) and value.get("errors"):
        # Check if GraphQL error is NOT_FOUND / FORBIDDEN auth issue vs generic error
        err_types = {str(e.get("type") or "").upper() for e in value["errors"] if isinstance(e, dict)}
        if err_types & {"FORBIDDEN", "UNAUTHORIZED"}:
            raise GateAuthError(f"GraphQL refused access on {endpoint.split('?')[0]}")
        raise GateInfraError("GitHub returned incomplete GraphQL evidence")
    return value


def _classify_check(check: dict[str, Any], sha: str, outcome: Optional[str], is_run: bool) -> str:
    """Classify one matched check-run or commit status against exact ``sha``."""
    observed_sha = check.get("head_sha", check.get("sha"))
    if observed_sha != sha:
        return "stale"
    if is_run and check.get("status") != "completed":
        return "pending"
    if outcome is None:
        return "non_success"
    if outcome == "success":
        return "success"
    if outcome == "failure":
        return "failure"
    if outcome == "pending":
        return "pending"
    # cancelled, timed_out, action_required, neutral, skipped, stale, error -> never accepted
    return "non_success"


def _worst_outcome(outcomes: list[str]) -> str:
    if not outcomes:
        return "missing"
    for label in _OUTCOME_PRIORITY:
        if label in outcomes:
            return label
    return "non_success"


def collect_acceptance(
    repo: str,
    number: int,
    *,
    hostname: str = "github.com",
    contract: Optional[str] = None,
    extra_required: Optional[list[tuple[str, Optional[int]]]] = None,
    api_fn: Optional[Callable[..., Any]] = None,
    env: Optional[dict[str, str]] = None,
    timeout: int = 30,
) -> dict[str, Any]:
    """Run exact-head PR acceptance verification and return a structured receipt dict."""
    api = gh_api if api_fn is None else api_fn
    pr_url = f"https://{hostname}/{repo}/pull/{number}"
    receipt: dict[str, Any] = {
        "ok": False,
        "classification": "missing",
        "repo": repo,
        "pr_number": number,
        "pr_url": pr_url,
        "pr_state": None,
        "base_ref": None,
        "head_sha": None,
        "required": [],
        "checks": [],
        "reasons": [],
        "detail": "",
    }

    try:
        mismatch = validate_contract(contract, repo, pr_url)
        if mismatch:
            receipt["classification"] = "contract_mismatch"
            receipt["detail"] = mismatch
            receipt["reasons"] = [mismatch]
            return receipt

        owner, name = repo.split("/", 1)
        gql_query = (
            f"{{repository(owner:{json.dumps(owner)},name:{json.dumps(name)}){{"
            f"pullRequest(number:{number:d}){{"
            "headRefOid baseRefName state "
            "baseRef{branchProtectionRule{requiredStatusChecks{context app{databaseId}}}}"
            "}}}"
        )
        gql_data = api("graphql", query=gql_query, hostname=hostname, env=env, timeout=timeout)
        repository = (gql_data.get("data") or {}).get("repository")
        if repository is None:
            # Private repo invisible to current login resolves to null in GraphQL.
            raise GateAuthError(f"HTTP 404 on graphql {repo}")
        pr = repository.get("pullRequest")
        if pr is None:
            receipt["classification"] = "missing"
            receipt["detail"] = f"Pull request {repo}#{number} was not found."
            receipt["reasons"] = [receipt["detail"]]
            return receipt

        sha = pr.get("headRefOid")
        branch = pr.get("baseRefName")
        pr_state = pr.get("state")
        receipt["head_sha"] = sha
        receipt["base_ref"] = branch
        receipt["pr_state"] = pr_state

        if pr_state not in {"OPEN", "MERGED"}:
            receipt["classification"] = "closed"
            receipt["detail"] = f"PR is {pr_state} (only OPEN or MERGED PRs can be accepted)."
            receipt["reasons"] = [receipt["detail"]]
            return receipt
        if not isinstance(sha, str) or not _SHA40_RE.fullmatch(sha) or not isinstance(branch, str) or not branch:
            receipt["classification"] = "stale"
            receipt["detail"] = "PR current head SHA or base branch is unavailable."
            receipt["reasons"] = [receipt["detail"]]
            return receipt

        # Gather required status checks from classic branch protection + REST rulesets + CLI extras.
        required_sources: dict[tuple[str, Optional[int]], set[str]] = {}

        protection = (pr.get("baseRef") or {}).get("branchProtectionRule") or {}
        for item in protection.get("requiredStatusChecks") or []:
            ctx = item.get("context")
            if isinstance(ctx, str) and ctx:
                app_id = (item.get("app") or {}).get("databaseId")
                required_sources.setdefault((ctx, app_id), set()).add("classic_protection")

        rules_pages = api(
            f"repos/{repo}/rules/branches/{quote(branch, safe='')}?per_page=100",
            paginate=True,
            hostname=hostname,
            env=env,
            timeout=timeout,
        )
        if not isinstance(rules_pages, list):
            raise GateInfraError("Unexpected rulesets pagination payload")
        for page in rules_pages:
            if not isinstance(page, list):
                raise GateInfraError("Unexpected rulesets page shape")
            for rule in page:
                if isinstance(rule, dict) and rule.get("type") == "required_status_checks":
                    params = rule.get("parameters") or {}
                    for item in params.get("required_status_checks") or []:
                        ctx = item.get("context")
                        if isinstance(ctx, str) and ctx:
                            app_id = item.get("integration_id")
                            required_sources.setdefault((ctx, app_id), set()).add("ruleset")

        for ctx, app_id in extra_required or []:
            required_sources.setdefault((ctx, app_id), set()).add("cli")

        sorted_required = sorted(required_sources.keys(), key=lambda pair: (pair[0], -999 if pair[1] is None else pair[1]))
        receipt["required"] = [
            {"context": ctx, "app_id": app_id, "sources": sorted(required_sources[(ctx, app_id)])}
            for ctx, app_id in sorted_required
        ]

        if not sorted_required:
            receipt["classification"] = "no_required_checks"
            receipt["detail"] = (
                f"No repository-required checks are configured for {repo} base branch {branch!r}; "
                "pass --require-context explicitly or treat this task as local-only."
            )
            receipt["reasons"] = [receipt["detail"]]
            return receipt

        # Paginate exact-head check-runs with completeness verification.
        check_pages = api(
            f"repos/{repo}/commits/{sha}/check-runs?per_page=100&filter=latest",
            paginate=True,
            hostname=hostname,
            env=env,
            timeout=timeout,
        )
        if not isinstance(check_pages, list) or not check_pages:
            raise GateInfraError("Empty check-runs pagination response")
        expected_total = check_pages[0].get("total_count")
        if not isinstance(expected_total, int) or isinstance(expected_total, bool) or expected_total < 0:
            raise GateInfraError("Missing total_count in check-runs response")
        runs: list[dict[str, Any]] = []
        for page in check_pages:
            if not isinstance(page, dict) or page.get("total_count") != expected_total:
                raise GateInfraError("Incomplete or shifting check-run pagination (total_count changed)")
            runs.extend(page.get("check_runs") or [])
        if len({r["id"] for r in runs}) != expected_total:
            raise GateInfraError(
                f"Incomplete check-run pagination: got {len({r['id'] for r in runs})} unique runs, expected {expected_total}"
            )

        # Paginate exact-head legacy commit statuses.
        status_pages = api(
            f"repos/{repo}/commits/{sha}/statuses?per_page=100",
            paginate=True,
            hostname=hostname,
            env=env,
            timeout=timeout,
        )
        if not isinstance(status_pages, list):
            raise GateInfraError("Unexpected commit statuses pagination payload")
        statuses = [
            {**s, "sha": sha}
            for page in status_pages
            if isinstance(page, list)
            for s in page
            if isinstance(s, dict)
        ]

        outcomes: list[str] = []
        reasons: list[str] = []

        for context, app_id in sorted_required:
            any_app = app_id in (None, -1)
            matching_runs = [
                r
                for r in runs
                if r.get("name") == context
                and (any_app or (r.get("app") or {}).get("id") == app_id)
            ]
            observed_statuses = [s for s in statuses if s.get("context") == context]
            latest_status = max(observed_statuses, key=lambda s: s["id"]) if observed_statuses else None

            # Status APIs expose creator actor, NOT originating GitHub App ID.
            selected: list[dict[str, Any]] = matching_runs + ([latest_status] if (latest_status and any_app) else [])

            if not selected:
                if latest_status is not None and not any_app:
                    outcomes.append("unverifiable_app")
                    receipt["checks"].append({
                        "name": context,
                        "source": "commit_status",
                        "id": latest_status["id"],
                        "url": latest_status.get("target_url"),
                        "head_sha": sha,
                        "classification": "unverifiable_app",
                        "conclusion": latest_status.get("state"),
                        "required_app_id": app_id,
                    })
                    reasons.append(
                        f"required check {context!r} requires GitHub App ID {app_id}, "
                        "but only a legacy commit status exists (GitHub status API does not expose App ID)"
                    )
                else:
                    outcomes.append("missing")
                    receipt["checks"].append({
                        "name": context,
                        "source": None,
                        "id": None,
                        "url": None,
                        "head_sha": sha,
                        "classification": "missing",
                        "conclusion": None,
                        "required_app_id": app_id,
                    })
                    app_note = "" if any_app else f" (app_id={app_id})"
                    reasons.append(f"required check {context!r}{app_note} has not reported for head {sha[:12]}")
                continue

            for check in selected:
                is_run = "conclusion" in check
                outcome = check.get("conclusion") if is_run else check.get("state")
                classification = _classify_check(check, sha, outcome, is_run)
                outcomes.append(classification)
                entry = {
                    "name": context,
                    "source": "check_run" if is_run else "commit_status",
                    "id": check["id"],
                    "url": check.get("html_url") or check.get("target_url"),
                    "head_sha": check.get("head_sha", check.get("sha")),
                    "classification": classification,
                    "status": check.get("status") if is_run else check.get("state"),
                    "conclusion": outcome,
                    "app_id": (check.get("app") or {}).get("id") if is_run else None,
                    "required_app_id": app_id,
                }
                receipt["checks"].append(entry)
                if classification != "success":
                    reasons.append(
                        f"required check {context!r} ({entry['source']} #{check['id']}) "
                        f"classified as {classification} (status={entry['status']!r}, conclusion={outcome!r})"
                    )

        # Post-pagination TOCTOU re-read: old-head successes are never transferable.
        current = api(f"repos/{repo}/pulls/{number}", hostname=hostname, env=env, timeout=timeout)
        cur_sha = (current.get("head") or {}).get("sha")
        cur_branch = (current.get("base") or {}).get("ref")
        cur_state = current.get("state")
        cur_merged = bool(current.get("merged"))
        if cur_sha != sha or cur_branch != branch or (cur_state == "closed" and not cur_merged):
            receipt["classification"] = "stale"
            receipt["detail"] = (
                f"PR head/base/state changed while collecting evidence (TOCTOU): "
                f"head {sha[:12]}->{str(cur_sha)[:12]}, base {branch!r}->{cur_branch!r}, "
                f"state={cur_state!r}, merged={cur_merged}. Retry."
            )
            receipt["reasons"] = [receipt["detail"]]
            receipt["ok"] = False
            return receipt

        final_class = _worst_outcome(outcomes)
        receipt["classification"] = final_class
        receipt["ok"] = final_class == "success"
        receipt["reasons"] = reasons
        if receipt["ok"]:
            receipt["detail"] = f"All {len(sorted_required)} required check(s) succeeded on exact head {sha[:12]}."
        else:
            receipt["detail"] = "; ".join(reasons) if reasons else f"PR acceptance failed ({final_class})."
        return receipt

    except GateAuthError as exc:
        receipt["classification"] = "auth"
        receipt["detail"] = f"GitHub authentication/authorization error: {exc}"
        receipt["reasons"] = [receipt["detail"]]
        return receipt
    except (GateInfraError, KeyError, TypeError, ValueError, IndexError) as exc:
        receipt["classification"] = "infra"
        receipt["detail"] = f"GitHub acceptance evidence unavailable or incomplete: {exc}"
        receipt["reasons"] = [receipt["detail"]]
        return receipt


def exit_code_for(receipt: dict[str, Any]) -> int:
    if receipt.get("ok") is True and receipt.get("classification") == "success":
        return EXIT_ACCEPTED
    if receipt.get("classification") in _BLOCKED_CLASSIFICATIONS:
        return EXIT_BLOCKED
    return EXIT_ERROR


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pr-accept-check",
        description="Verify all required GitHub status checks pass on a PR's exact current head SHA (read-only).",
    )
    parser.add_argument(
        "target",
        nargs="?",
        help="PR target as OWNER/REPO#NUMBER or https://github.com/OWNER/REPO/pull/NUMBER",
    )
    parser.add_argument("--repo", help="Repository OWNER/REPO (use with --pr)")
    parser.add_argument("--pr", type=int, help="Pull request number (use with --repo)")
    parser.add_argument("--hostname", default="github.com", help="GitHub hostname (default: github.com)")
    parser.add_argument(
        "--contract",
        help="Optional completion contract (OWNER/REPO or exact PR URL) the PR must match",
    )
    parser.add_argument(
        "--require-context",
        action="append",
        default=[],
        metavar="CONTEXT[:APP_ID]",
        help="Additional required check context (repeatable; optional :APP_ID pin)",
    )
    parser.add_argument(
        "--gh-config-dir",
        help="Explicit GH_CONFIG_DIR (scrubs ambient GH_TOKEN/GITHUB_TOKEN/GHE vars for strict identity scoping)",
    )
    parser.add_argument(
        "--gh-token-env",
        help="Explicit env var holding the GitHub token (scrubs ambient GH/GHE vars; fails closed if unset)",
    )
    parser.add_argument("--timeout", type=int, default=30, help="Per-API-call timeout in seconds (default: 30)")
    parser.add_argument("--compact", action="store_true", help="Emit compact single-line JSON")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        repo, number, _ = parse_pr_target(
            args.target, repo=args.repo, pr_number=args.pr, hostname=args.hostname
        )
        extra_required = [parse_extra_context(spec) for spec in args.require_context]
        env = build_gh_env(gh_config_dir=args.gh_config_dir, gh_token_env=args.gh_token_env)
    except ValueError as exc:
        err = {
            "ok": False,
            "classification": "invalid_args",
            "detail": str(exc),
            "reasons": [str(exc)],
        }
        print(json.dumps(err, indent=None if args.compact else 2))
        return EXIT_ERROR

    receipt = collect_acceptance(
        repo,
        number,
        hostname=args.hostname,
        contract=args.contract,
        extra_required=extra_required,
        env=env,
        timeout=args.timeout,
    )
    print(json.dumps(receipt, indent=None if args.compact else 2))
    return exit_code_for(receipt)


if __name__ == "__main__":
    raise SystemExit(main())
