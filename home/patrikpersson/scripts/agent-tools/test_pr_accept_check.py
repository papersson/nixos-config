#!/usr/bin/env python3
"""Comprehensive stdlib unittest suite for pr_accept_check.py."""
from __future__ import annotations

import io
import json
import os
import subprocess
import unittest
from contextlib import redirect_stdout
from unittest import mock

import pr_accept_check as pac

SHA_A = "a" * 40
SHA_B = "b" * 40


def _gql_pr(
    *,
    sha: str = SHA_A,
    base: str = "main",
    state: str = "OPEN",
    classic_checks: list[dict] | None = None,
    pr_missing: bool = False,
    repo_null: bool = False,
) -> dict:
    if repo_null:
        return {"data": {"repository": None}}
    if pr_missing:
        return {"data": {"repository": {"pullRequest": None}}}
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "headRefOid": sha,
                    "baseRefName": base,
                    "state": state,
                    "baseRef": {
                        "branchProtectionRule": (
                            {"requiredStatusChecks": classic_checks}
                            if classic_checks is not None
                            else None
                        )
                    },
                }
            }
        }
    }


def _make_fake_api(
    *,
    gql_response: dict | None = None,
    rules_pages: list[list[dict]] | None = None,
    check_pages: list[dict] | None = None,
    status_pages: list[list[dict]] | None = None,
    reread_pr: dict | None = None,
    on_call=None,
):
    """Build a deterministic fake `api_fn` recording all endpoints called."""
    calls: list[dict] = []

    def fake_api(endpoint: str, *, query=None, paginate=False, hostname="github.com", env=None, timeout=30):
        calls.append({"endpoint": endpoint, "query": query, "paginate": paginate, "hostname": hostname, "env": env})
        if on_call is not None:
            override = on_call(endpoint, calls)
            if override is not None:
                return override
        if endpoint == "graphql":
            return gql_response if gql_response is not None else _gql_pr(
                classic_checks=[{"context": "ci/test", "app": {"databaseId": 15368}}]
            )
        if "/rules/branches/" in endpoint:
            assert paginate is True
            return rules_pages if rules_pages is not None else [[]]
        if "/check-runs" in endpoint:
            assert paginate is True
            assert "filter=latest" in endpoint
            return check_pages if check_pages is not None else [
                {
                    "total_count": 1,
                    "check_runs": [
                        {
                            "id": 101,
                            "name": "ci/test",
                            "head_sha": SHA_A,
                            "status": "completed",
                            "conclusion": "success",
                            "app": {"id": 15368},
                            "html_url": "https://github.com/acme/repo/runs/101",
                        }
                    ],
                }
            ]
        if "/statuses" in endpoint:
            assert paginate is True
            return status_pages if status_pages is not None else [[]]
        if "/pulls/" in endpoint:
            return reread_pr if reread_pr is not None else {
                "head": {"sha": SHA_A},
                "base": {"ref": "main"},
                "state": "open",
                "merged": False,
            }
        raise AssertionError(f"Unexpected endpoint: {endpoint}")

    return fake_api, calls


class TargetAndContractParsingTests(unittest.TestCase):
    def test_parse_shorthand_and_url_and_flags(self):
        self.assertEqual(
            pac.parse_pr_target("papersson/papershop#37"),
            ("papersson/papershop", 37, "https://github.com/papersson/papershop/pull/37"),
        )
        self.assertEqual(
            pac.parse_pr_target("https://github.com/papersson/papershop/pull/37/"),
            ("papersson/papershop", 37, "https://github.com/papersson/papershop/pull/37"),
        )
        self.assertEqual(
            pac.parse_pr_target(repo="acme/widget", pr_number=9),
            ("acme/widget", 9, "https://github.com/acme/widget/pull/9"),
        )

    def test_parse_rejects_bad_targets(self):
        for bad in ("acme/repo#0", "acme/repo", "https://evil.example/acme/repo/pull/1", "not-a-pr"):
            with self.assertRaises(ValueError):
                pac.parse_pr_target(bad)

    def test_parse_extra_context(self):
        self.assertEqual(pac.parse_extra_context("ci/build"), ("ci/build", None))
        self.assertEqual(pac.parse_extra_context("ci/build:15368"), ("ci/build", 15368))
        self.assertEqual(pac.parse_extra_context("ci/build:-1"), ("ci/build", -1))
        self.assertEqual(pac.parse_extra_context("check:with:colons"), ("check:with:colons", None))
        with self.assertRaises(ValueError):
            pac.parse_extra_context("   ")
        with self.assertRaises(ValueError):
            pac.parse_extra_context(":15368")

    def test_contract_mismatch_refused_before_api(self):
        fake_api, calls = _make_fake_api()
        rec = pac.collect_acceptance(
            "other/repo", 7, contract="acme/repo", api_fn=fake_api
        )
        self.assertFalse(rec["ok"])
        self.assertEqual(rec["classification"], "contract_mismatch")
        self.assertEqual(pac.exit_code_for(rec), pac.EXIT_BLOCKED)
        self.assertEqual(calls, [])

        rec2 = pac.collect_acceptance(
            "acme/repo",
            8,
            contract="https://github.com/acme/repo/pull/7",
            api_fn=fake_api,
        )
        self.assertEqual(rec2["classification"], "contract_mismatch")
        self.assertEqual(calls, [])


class AcceptanceLogicTests(unittest.TestCase):
    def test_classic_protection_green_accepted(self):
        fake_api, calls = _make_fake_api()
        rec = pac.collect_acceptance("acme/repo", 7, api_fn=fake_api)
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["classification"], "success")
        self.assertEqual(pac.exit_code_for(rec), pac.EXIT_ACCEPTED)
        self.assertEqual(rec["head_sha"], SHA_A)
        self.assertEqual(len(calls), 5)
        gql = calls[0]["query"]
        self.assertEqual(gql.count("{"), gql.count("}"))
        self.assertIn('owner:"acme",name:"repo"', gql)
        self.assertTrue(calls[-1]["endpoint"].endswith("/pulls/7"))

    def test_merged_pr_accepted(self):
        fake_api, _ = _make_fake_api(
            gql_response=_gql_pr(
                state="MERGED",
                classic_checks=[{"context": "ci/test", "app": {"databaseId": 15368}}],
            ),
            reread_pr={"head": {"sha": SHA_A}, "base": {"ref": "main"}, "state": "closed", "merged": True},
        )
        rec = pac.collect_acceptance("acme/repo", 7, api_fn=fake_api)
        self.assertTrue(rec["ok"])
        self.assertEqual(pac.exit_code_for(rec), pac.EXIT_ACCEPTED)

    def test_closed_unmerged_pr_blocked(self):
        fake_api, calls = _make_fake_api(
            gql_response=_gql_pr(
                state="CLOSED",
                classic_checks=[{"context": "ci/test", "app": {"databaseId": 15368}}],
            ),
        )
        rec = pac.collect_acceptance("acme/repo", 7, api_fn=fake_api)
        self.assertFalse(rec["ok"])
        self.assertEqual(rec["classification"], "closed")
        self.assertEqual(pac.exit_code_for(rec), pac.EXIT_BLOCKED)
        self.assertEqual(len(calls), 1)

    def test_rulesets_paginated_merged_with_classic_protection(self):
        fake_api, _ = _make_fake_api(
            gql_response=_gql_pr(
                classic_checks=[{"context": "classic-check", "app": {"databaseId": 10}}]
            ),
            rules_pages=[
                [{"type": "deletion"}],
                [
                    {
                        "type": "required_status_checks",
                        "parameters": {
                            "required_status_checks": [
                                {"context": "ruleset-check", "integration_id": 20},
                                {"context": "any-app-status", "integration_id": -1},
                            ]
                        },
                    }
                ],
            ],
            check_pages=[
                {
                    "total_count": 2,
                    "check_runs": [
                        {
                            "id": 1,
                            "name": "classic-check",
                            "head_sha": SHA_A,
                            "status": "completed",
                            "conclusion": "success",
                            "app": {"id": 10},
                        },
                        {
                            "id": 2,
                            "name": "ruleset-check",
                            "head_sha": SHA_A,
                            "status": "completed",
                            "conclusion": "success",
                            "app": {"id": 20},
                        },
                    ],
                }
            ],
            status_pages=[
                [{"id": 5, "context": "any-app-status", "state": "failure"}],
                [{"id": 9, "context": "any-app-status", "state": "success", "target_url": "https://ci.example/9"}],
            ],
        )
        rec = pac.collect_acceptance("acme/repo", 12, api_fn=fake_api)
        self.assertTrue(rec["ok"], rec)
        self.assertEqual(len(rec["required"]), 3)
        sources_by_ctx = {r["context"]: r["sources"] for r in rec["required"]}
        self.assertEqual(sources_by_ctx["classic-check"], ["classic_protection"])
        self.assertEqual(sources_by_ctx["ruleset-check"], ["ruleset"])
        self.assertEqual(sources_by_ctx["any-app-status"], ["ruleset"])

    def test_zero_required_checks_fails_closed(self):
        fake_api, calls = _make_fake_api(
            gql_response=_gql_pr(classic_checks=[]),
            rules_pages=[[]],
        )
        rec = pac.collect_acceptance("acme/repo", 7, api_fn=fake_api)
        self.assertFalse(rec["ok"])
        self.assertEqual(rec["classification"], "no_required_checks")
        self.assertEqual(pac.exit_code_for(rec), pac.EXIT_BLOCKED)
        # Stops after GraphQL + rulesets; no wasted check-runs calls
        self.assertEqual(len(calls), 2)

    def test_cli_extra_required_context_gates_unprotected_repo(self):
        fake_api, _ = _make_fake_api(
            gql_response=_gql_pr(classic_checks=[]),
            rules_pages=[[]],
            check_pages=[
                {
                    "total_count": 1,
                    "check_runs": [
                        {
                            "id": 77,
                            "name": "nix-flake-check",
                            "head_sha": SHA_A,
                            "status": "completed",
                            "conclusion": "success",
                            "app": {"id": 15368},
                        }
                    ],
                }
            ],
        )
        rec = pac.collect_acceptance(
            "papersson/nixos-config",
            1,
            extra_required=[("nix-flake-check", 15368)],
            api_fn=fake_api,
        )
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["required"][0]["sources"], ["cli"])

    def test_paginated_check_runs_over_100_items_and_incomplete_pagination_error(self):
        page1_runs = [
            {
                "id": 1000 + i,
                "name": "optional",
                "head_sha": SHA_A,
                "status": "completed",
                "conclusion": "skipped",
                "app": {"id": 15368},
            }
            for i in range(100)
        ]
        target_run = {
            "id": 42,
            "name": "ci/test",
            "head_sha": SHA_A,
            "status": "completed",
            "conclusion": "success",
            "app": {"id": 15368},
        }
        fake_ok, _ = _make_fake_api(
            check_pages=[
                {"total_count": 101, "check_runs": page1_runs},
                {"total_count": 101, "check_runs": [target_run]},
            ]
        )
        rec_ok = pac.collect_acceptance("acme/repo", 7, api_fn=fake_ok)
        self.assertTrue(rec_ok["ok"])
        self.assertEqual(rec_ok["checks"][0]["id"], 42)

        # Truncated second page -> incomplete pagination -> infra error (exit 2)
        fake_trunc, _ = _make_fake_api(
            check_pages=[
                {"total_count": 101, "check_runs": page1_runs},
                {"total_count": 101, "check_runs": []},
            ]
        )
        rec_trunc = pac.collect_acceptance("acme/repo", 7, api_fn=fake_trunc)
        self.assertFalse(rec_trunc["ok"])
        self.assertEqual(rec_trunc["classification"], "infra")
        self.assertEqual(pac.exit_code_for(rec_trunc), pac.EXIT_ERROR)

        # Shifting total_count across pages -> infra error (exit 2)
        fake_shift, _ = _make_fake_api(
            check_pages=[
                {"total_count": 101, "check_runs": page1_runs},
                {"total_count": 102, "check_runs": [target_run]},
            ]
        )
        rec_shift = pac.collect_acceptance("acme/repo", 7, api_fn=fake_shift)
        self.assertEqual(rec_shift["classification"], "infra")
        self.assertEqual(pac.exit_code_for(rec_shift), pac.EXIT_ERROR)

    def test_unverifiable_app_refusal_for_commit_status_with_app_pin(self):
        fake_api, _ = _make_fake_api(
            gql_response=_gql_pr(
                classic_checks=[{"context": "external-ci", "app": {"databaseId": 9999}}]
            ),
            check_pages=[{"total_count": 0, "check_runs": []}],
            status_pages=[
                [
                    {
                        "id": 555,
                        "context": "external-ci",
                        "state": "success",
                        "target_url": "https://ci.example/555",
                    }
                ]
            ],
        )
        rec = pac.collect_acceptance("acme/repo", 7, api_fn=fake_api)
        self.assertFalse(rec["ok"])
        self.assertEqual(rec["classification"], "unverifiable_app")
        self.assertEqual(pac.exit_code_for(rec), pac.EXIT_BLOCKED)
        self.assertEqual(rec["checks"][0]["classification"], "unverifiable_app")
        self.assertEqual(rec["checks"][0]["required_app_id"], 9999)

    def test_wrong_app_id_check_run_treated_as_missing(self):
        fake_api, _ = _make_fake_api(
            gql_response=_gql_pr(
                classic_checks=[{"context": "ci/test", "app": {"databaseId": 15368}}]
            ),
            check_pages=[
                {
                    "total_count": 1,
                    "check_runs": [
                        {
                            "id": 101,
                            "name": "ci/test",
                            "head_sha": SHA_A,
                            "status": "completed",
                            "conclusion": "success",
                            "app": {"id": 99999},  # spoofed / wrong GitHub App!
                        }
                    ],
                }
            ],
        )
        rec = pac.collect_acceptance("acme/repo", 7, api_fn=fake_api)
        self.assertFalse(rec["ok"])
        self.assertEqual(rec["classification"], "missing")
        self.assertEqual(pac.exit_code_for(rec), pac.EXIT_BLOCKED)

    def test_toctou_head_shift_base_retarget_and_close_mid_check(self):
        # Case 1: force-push shifts head SHA before post-pagination re-read
        fake_head, _ = _make_fake_api(
            reread_pr={"head": {"sha": SHA_B}, "base": {"ref": "main"}, "state": "open", "merged": False}
        )
        rec_head = pac.collect_acceptance("acme/repo", 7, api_fn=fake_head)
        self.assertFalse(rec_head["ok"])
        self.assertEqual(rec_head["classification"], "stale")
        self.assertEqual(pac.exit_code_for(rec_head), pac.EXIT_BLOCKED)
        self.assertIn("TOCTOU", rec_head["detail"])

        # Case 2: base branch retargeted mid-check
        fake_base, _ = _make_fake_api(
            reread_pr={"head": {"sha": SHA_A}, "base": {"ref": "release"}, "state": "open", "merged": False}
        )
        rec_base = pac.collect_acceptance("acme/repo", 7, api_fn=fake_base)
        self.assertEqual(rec_base["classification"], "stale")
        self.assertEqual(pac.exit_code_for(rec_base), pac.EXIT_BLOCKED)

        # Case 3: PR closed unmerged mid-check
        fake_close, _ = _make_fake_api(
            reread_pr={"head": {"sha": SHA_A}, "base": {"ref": "main"}, "state": "closed", "merged": False}
        )
        rec_close = pac.collect_acceptance("acme/repo", 7, api_fn=fake_close)
        self.assertEqual(rec_close["classification"], "stale")
        self.assertEqual(pac.exit_code_for(rec_close), pac.EXIT_BLOCKED)

    def test_every_non_success_conclusion_and_pending_status_blocked(self):
        cases = [
            ("in_progress", None, "pending"),
            ("queued", None, "pending"),
            ("completed", "failure", "failure"),
            ("completed", "cancelled", "non_success"),
            ("completed", "timed_out", "non_success"),
            ("completed", "action_required", "non_success"),
            ("completed", "neutral", "non_success"),
            ("completed", "skipped", "non_success"),
            ("completed", None, "non_success"),
        ]
        for status, conclusion, expected in cases:
            with self.subTest(status=status, conclusion=conclusion):
                fake_api, _ = _make_fake_api(
                    check_pages=[
                        {
                            "total_count": 1,
                            "check_runs": [
                                {
                                    "id": 101,
                                    "name": "ci/test",
                                    "head_sha": SHA_A,
                                    "status": status,
                                    "conclusion": conclusion,
                                    "app": {"id": 15368},
                                }
                            ],
                        }
                    ]
                )
                rec = pac.collect_acceptance("acme/repo", 7, api_fn=fake_api)
                self.assertFalse(rec["ok"])
                self.assertEqual(rec["classification"], expected)
                self.assertEqual(pac.exit_code_for(rec), pac.EXIT_BLOCKED)

    def test_failure_takes_priority_over_pending_regardless_of_alpha_order(self):
        fake_api, _ = _make_fake_api(
            gql_response=_gql_pr(
                classic_checks=[
                    {"context": "aaa-pending", "app": {"databaseId": 15368}},
                    {"context": "zzz-failing", "app": {"databaseId": 15368}},
                ]
            ),
            check_pages=[
                {
                    "total_count": 2,
                    "check_runs": [
                        {
                            "id": 1,
                            "name": "aaa-pending",
                            "head_sha": SHA_A,
                            "status": "in_progress",
                            "conclusion": None,
                            "app": {"id": 15368},
                        },
                        {
                            "id": 2,
                            "name": "zzz-failing",
                            "head_sha": SHA_A,
                            "status": "completed",
                            "conclusion": "failure",
                            "app": {"id": 15368},
                        },
                    ],
                }
            ],
        )
        rec = pac.collect_acceptance("acme/repo", 7, api_fn=fake_api)
        self.assertEqual(rec["classification"], "failure")
        self.assertEqual(len(rec["reasons"]), 2)

    def test_stale_check_run_head_sha_rejected(self):
        fake_api, _ = _make_fake_api(
            check_pages=[
                {
                    "total_count": 1,
                    "check_runs": [
                        {
                            "id": 101,
                            "name": "ci/test",
                            "head_sha": SHA_B,  # mismatched head_sha inside check-run payload
                            "status": "completed",
                            "conclusion": "success",
                            "app": {"id": 15368},
                        }
                    ],
                }
            ]
        )
        rec = pac.collect_acceptance("acme/repo", 7, api_fn=fake_api)
        self.assertFalse(rec["ok"])
        self.assertEqual(rec["classification"], "stale")
        self.assertEqual(pac.exit_code_for(rec), pac.EXIT_BLOCKED)


class SubprocessAuthAndEnvTests(unittest.TestCase):
    def test_null_repository_classified_as_auth_exit_2(self):
        fake_api, _ = _make_fake_api(gql_response=_gql_pr(repo_null=True))
        rec = pac.collect_acceptance("private/repo", 1, api_fn=fake_api)
        self.assertFalse(rec["ok"])
        self.assertEqual(rec["classification"], "auth")
        self.assertEqual(pac.exit_code_for(rec), pac.EXIT_ERROR)

    def test_gh_api_maps_401_403_404_and_exit_4_to_auth_without_leaking_stderr(self):
        secret_stderr = "gh: HTTP 403 Forbidden (token=ghp_SUPERSECRET123456)"
        with mock.patch(
            "subprocess.run",
            side_effect=subprocess.CalledProcessError(1, ["gh"], stderr=secret_stderr),
        ):
            with self.assertRaises(pac.GateAuthError) as ctx:
                pac.gh_api("repos/acme/repo/rules/branches/main?per_page=100")
            self.assertNotIn("SUPERSECRET", str(ctx.exception))
            self.assertIn("HTTP 403", str(ctx.exception))

        with mock.patch(
            "subprocess.run",
            side_effect=subprocess.CalledProcessError(4, ["gh"], stderr="not logged in"),
        ):
            with self.assertRaises(pac.GateAuthError):
                pac.gh_api("graphql", query="{}")

        with mock.patch(
            "subprocess.run",
            side_effect=subprocess.TimeoutExpired(["gh"], 30),
        ):
            with self.assertRaises(pac.GateInfraError):
                pac.gh_api("graphql", query="{}")

    def test_gh_api_graphql_not_found_distinguishes_missing_pr_from_invisible_repo(self):
        pr_missing_out = json.dumps({
            "data": {"repository": {"pullRequest": None}},
            "errors": [{"type": "NOT_FOUND", "path": ["repository", "pullRequest"], "message": "not found"}],
        })
        with mock.patch(
            "subprocess.run",
            side_effect=subprocess.CalledProcessError(1, ["gh"], output=pr_missing_out, stderr="gh: not found"),
        ):
            data = pac.gh_api("graphql", query="{}")
            self.assertIsNone(data["data"]["repository"]["pullRequest"])

        repo_missing_out = json.dumps({
            "data": {"repository": None},
            "errors": [{"type": "NOT_FOUND", "path": ["repository"], "message": "not found"}],
        })
        with mock.patch(
            "subprocess.run",
            side_effect=subprocess.CalledProcessError(1, ["gh"], output=repo_missing_out, stderr="gh: not found"),
        ):
            with self.assertRaises(pac.GateAuthError):
                pac.gh_api("graphql", query="{}")

    def test_build_gh_env_scrubs_ambient_tokens_when_scoped(self):
        ambient = {
            "PATH": "/usr/bin",
            "GH_TOKEN": "ambient-tok",
            "GITHUB_TOKEN": "ambient-gh",
            "GH_ENTERPRISE_TOKEN": "ambient-ghe",
            "GITHUB_ENTERPRISE_TOKEN": "ambient-ghe2",
            "GH_HOST": "ghe.corp",
            "GH_CONFIG_DIR": "/ambient/gh",
            "MY_CI_TOKEN": "scoped-tok",
        }
        self.assertIsNone(pac.build_gh_env(base_env=ambient))

        scoped_dir = pac.build_gh_env(gh_config_dir="/tmp/scoped-gh", base_env=ambient)
        assert scoped_dir is not None
        self.assertEqual(scoped_dir["GH_CONFIG_DIR"], "/tmp/scoped-gh")
        for key in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_HOST"):
            self.assertNotIn(key, scoped_dir)

        scoped_tok = pac.build_gh_env(gh_token_env="MY_CI_TOKEN", base_env=ambient)
        assert scoped_tok is not None
        self.assertEqual(scoped_tok["GH_TOKEN"], "scoped-tok")
        self.assertNotIn("GH_CONFIG_DIR", scoped_tok)

        # Missing requested token env var fails closed via nonexistent GH_CONFIG_DIR pin
        missing_tok = pac.build_gh_env(gh_token_env="UNSET_VAR", base_env=ambient)
        assert missing_tok is not None
        self.assertNotIn("GH_TOKEN", missing_tok)
        self.assertIn("GH_CONFIG_DIR", missing_tok)

    def test_cli_main_exit_codes_and_json_output(self):
        fake_ok, _ = _make_fake_api()
        buf = io.StringIO()
        with mock.patch.object(pac, "gh_api", fake_ok), redirect_stdout(buf):
            rc = pac.main(["acme/repo#7", "--compact"])
        self.assertEqual(rc, pac.EXIT_ACCEPTED)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed["ok"])

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = pac.main(["not-valid-target"])
        self.assertEqual(rc2, pac.EXIT_ERROR)
        self.assertEqual(json.loads(buf2.getvalue())["classification"], "invalid_args")


if __name__ == "__main__":
    unittest.main()
