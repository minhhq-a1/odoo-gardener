#!/usr/bin/env python3
"""Unit tests for odoo-gardener scripts using Python stdlib unittest."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import guard_patch  # noqa: E402
import ratchet  # noqa: E402
import replay  # noqa: E402
import scan_weeds  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> None:
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")


class TestScanWeeds(unittest.TestCase):
    def test_detects_all_three_categories_and_ignores_legit_idioms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)

            # __init__.py with noqa: F401 must NOT be flagged
            (root / "__init__.py").write_text("from . import models  # noqa: F401\n", encoding="utf-8")

            # __manifest__.py with Enterprise dependency
            (root / "__manifest__.py").write_text(
                "{'name': 'Bad', 'depends': ['base', 'sale_shopee', 'web_enterprise']}\n",
                encoding="utf-8",
            )

            models_dir = root / "models"
            models_dir.mkdir()
            (models_dir / "bad_code.py").write_text(
                """
import re
import requests
import logging
from odoo import api, models
from odoo.exceptions import UserError, ValidationError

_logger = logging.getLogger(__name__)


class BadOrder(models.Model):
    _name = "bad.order"

    def create(self, vals):
        return {"id": 1}

    def process(self, items, access_token):
        PATTERN = re.compile(r"abc")
        session = {"delay": 0}
        for item in items:
            self.env["sale.order"].search([("name", "=", item)])
            re.search(r"abc", item)  # regex search must not trigger N+1
            PATTERN.search(item)  # compiled regex search must not trigger N+1

        # dict.get on variable named session must not trigger sec-http-no-timeout
        _ = session.get("delay", 0)

        # explained sudo should be allowed; non-sudo search uses ir.rule so no false positive
        self.env["res.partner"].sudo().search([])
        self.env["res.partner"].sudo().browse([1])
        self.env["sale.order"].search([("channel_store_id", "=", 1)])
        # with_company protects multi-company sudo search
        self.env["sale.order"].sudo().with_company(1).search([("name", "=", "S1")])
        # missing company_id in sudo search (both direct and via with_context)
        self.env["sale.order"].sudo().search([("name", "=", "S1")])
        # intentional sudo for company-check test
        self.env["sale.order"].sudo().with_context(active_test=False).search([("name", "=", "S2")])

        # polymorphic env.get(dynamic).browse inside loop should NOT trigger orm-n-plus-one,
        # while static env.get("sale.order").browse inside loop SHOULD trigger it
        for item in items:
            dyn_model = self.env.get(item["res_model"])
            if dyn_model is not None:
                dyn_model.browse(1)
            static_model = self.env.get("sale.order")
            if static_model is not None:
                static_model.browse(1)

        # company_id present in sudo search
        self.env["account.move"].sudo().search([("state", "=", "posted"), ("company_id", "=", 1)])
        # store relation with prefix-polish OR on other fields is safe
        self.env["sale.order"].sudo().search([("channel_store_id", "=", 1), "|", ("name", "=", "S1"), ("client_order_ref", "=", "S1")])
        # store_id in list is safe
        self.env["stock.picking"].sudo().search([("store_id", "in", [1, 2])])
        # OR branch where both branches enforce company_id is safe
        self.env["sale.order"].sudo().search(["|", ("company_id", "=", 1), ("company_id", "=", False)])
        # dotted company_id path is safe
        self.env["stock.move"].sudo().search([("picking_id.company_id", "=", 1)])
        # unsafe OR branch (right branch lacks company/store scope) must still trigger
        self.env["sale.order"].sudo().search(["|", ("company_id", "=", 1), ("name", "=", "S3")])
        # unsafe != operator on company_id must still trigger
        self.env["sale.order"].sudo().search([("company_id", "!=", False)])

        requests.post("https://api.example.com", json={"a": 1})
        requests.get("https://api.example.com", timeout=5)

        _logger.info("Using token %s", access_token)
        _logger.info("Token expired, refreshing")

        x = 1  # noqa
        y = 2  # type: ignore

        # HACK
        # workaround: fix later
        # WORKAROUND: Shopee API returns 500 when batch exceeds 50 items
        # HACK #412
        msg = "# HACK"

        if not items:
            raise UserError("Hardcoded untranslated error")
        raise ValidationError(self.env._("Translated error"))
""",
                encoding="utf-8",
            )

            # SyntaxError file should emit warning without crashing
            (models_dir / "broken.py").write_text("def broken(:\n", encoding="utf-8")

            # .github/scripts/ should skip orm-* rules (e.g. .sudo() in odoo shell upgrade scripts)
            gh_scripts = root / ".github" / "scripts"
            gh_scripts.mkdir(parents=True)
            (gh_scripts / "check_upgrade.py").write_text(
                'Order = env["sale.order"].sudo()\nfor i in [1]:\n    Order.browse(i)\n',
                encoding="utf-8",
            )

            # Test file mocking external HTTP transport (requests.post) should NOT trigger overmocked
            tests_dir = root / "tests"
            tests_dir.mkdir()
            (tests_dir / "test_http_boundary.py").write_text(
                """
from unittest.mock import patch

@patch("requests.post")
@patch("requests.get")
@patch("requests.put")
def test_a(m1, m2, m3):
    assert True

@patch("odoo.addons.my_connector.api_client.requests.post")
@patch("requests.get")
@patch("requests.delete")
def test_b(m1, m2, m3):
    assert True

@patch("requests.post")
def test_c(m1):
    assert True
""",
                encoding="utf-8",
            )

            # Over-mocked test file (internal methods + assert_called)
            (tests_dir / "test_overmocked.py").write_text(
                """
from unittest.mock import patch

@patch("x.a")
@patch("x.b")
@patch("x.c")
def test_one(m1, m2, m3):
    m1.assert_called_once()
    m2.assert_called()

@patch("x.d")
@patch("x.e")
def test_two(m1, m2):
    m1.assert_called_with(1)

def test_three():
    assert True
""",
                encoding="utf-8",
            )

            # Create 3 commits touching models/bad_code.py for churn hotspot
            _git(root, "add", ".")
            _git(root, "commit", "-m", "c1")
            for i in (2, 3):
                p = models_dir / "bad_code.py"
                p.write_text(p.read_text(encoding="utf-8") + f"# touch {i}\n", encoding="utf-8")
                _git(root, "add", "models/bad_code.py")
                _git(root, "commit", "-m", f"c{i}")

            report = scan_weeds.scan_repository(root, commits=10, churn_threshold=3)
            rules = [f["rule"] for f in report["findings"]]

            self.assertIn("orm-missing-super", rules)
            self.assertIn("orm-n-plus-one", rules)
            self.assertIn("orm-search-no-company", rules)
            self.assertIn("orm-sudo-unexplained", rules)
            self.assertIn("sec-http-no-timeout", rules)
            self.assertIn("sec-logger-secret", rules)
            self.assertIn("sec-bad-suppression", rules)
            self.assertIn("comment-unexplained-workaround", rules)
            self.assertIn("compat-ee-depends", rules)
            self.assertIn("compat-untranslated-error", rules)
            self.assertIn("compat-overmocked-test", rules)

            # Verify __init__.py noqa: F401 was NOT flagged
            init_findings = [f for f in report["findings"] if f["file"] == "__init__.py"]
            self.assertEqual(init_findings, [])

            # Verify only 1 orm-sudo-unexplained (the second .sudo() without comment)
            sudo_findings = [f for f in report["findings"] if f["rule"] == "orm-sudo-unexplained"]
            self.assertEqual(len(sudo_findings), 1)

            # Verify 2 orm-n-plus-one (sale.order.search + static env.get("sale.order").browse; re.search & polymorphic skipped)
            n1_findings = [f for f in report["findings"] if f["rule"] == "orm-n-plus-one"]
            self.assertEqual(len(n1_findings), 2)

            # Verify 4 orm-search-no-company (direct sudo().search, with_context().search, unsafe OR, and !=)
            comp_findings = [f for f in report["findings"] if f["rule"] == "orm-search-no-company"]
            self.assertEqual(len(comp_findings), 4)

            # Verify 2 comment-unexplained-workaround (# HACK and # workaround: fix later)
            wa_findings = [f for f in report["findings"] if f["rule"] == "comment-unexplained-workaround"]
            self.assertEqual(len(wa_findings), 2)

            # Verify .github/scripts/ skipped orm-* rules
            gh_orm = [
                f
                for f in report["findings"]
                if f["file"].startswith(".github/scripts/") and f["rule"].startswith("orm-")
            ]
            self.assertEqual(gh_orm, [])

            # Verify HTTP boundary test was NOT flagged as overmocked
            overmock_files = [f["file"] for f in report["findings"] if f["rule"] == "compat-overmocked-test"]
            self.assertNotIn("tests/test_http_boundary.py", overmock_files)
            self.assertIn("tests/test_overmocked.py", overmock_files)

            # Verify only 1 sec-logger-secret (static message ignored)
            log_findings = [f for f in report["findings"] if f["rule"] == "sec-logger-secret"]
            self.assertEqual(len(log_findings), 1)

            # Verify only 1 compat-untranslated-error (self.env._ ignored)
            err_findings = [f for f in report["findings"] if f["rule"] == "compat-untranslated-error"]
            self.assertEqual(len(err_findings), 1)

            # Verify churn hotspot detected
            hotspot_files = [h["file"] for h in report["churn_hotspots"]]
            self.assertIn("models/bad_code.py", hotspot_files)
            self.assertTrue(any("SyntaxError" in w for w in report["warnings"]))

    def test_odoo_doctor_enrichment_and_missing_binary_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            (root / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(root, "add", "app.py")
            _git(root, "commit", "-m", "init")

            # Missing binary should warn cleanly without crashing
            with mock.patch("scan_weeds.shutil.which", return_value=None):
                summary, warnings = scan_weeds.run_odoo_doctor(root)
            self.assertIsNone(summary)
            self.assertTrue(any("not found" in w for w in warnings))

            # Present binary returning JSON should enrich report and format_human output
            sample_json = json.dumps(
                {
                    "overall_score": 82.5,
                    "modules": {
                        "sale_custom": {
                            "score": 82.5,
                            "fix_priorities": [
                                {
                                    "rule": "duplicate-xml-id",
                                    "file_path": "views/sale.xml",
                                    "line": 12,
                                    "roi": 10.0,
                                    "score_gain": 4.7,
                                    "fixable": False,
                                },
                                {
                                    "rule": "missing-translation",
                                    "file_path": "models/sale.py",
                                    "line": 44,
                                    "roi": 2.0,
                                    "score_gain": 1.1,
                                    "fixable": True,
                                },
                            ],
                        }
                    },
                }
            )
            fake_proc = subprocess.CompletedProcess(
                args=["odoo-doctor", "scan", str(root), "--json"],
                returncode=1,
                stdout=sample_json,
                stderr="",
            )
            with mock.patch("scan_weeds.shutil.which", return_value="/usr/local/bin/odoo-doctor"), mock.patch(
                "scan_weeds.subprocess.run", return_value=fake_proc
            ):
                report = scan_weeds.scan_repository(root, commits=5, include_odoo_doctor=True)

            self.assertIn("odoo_doctor", report)
            self.assertEqual(report["odoo_doctor"]["overall_score"], 82.5)
            self.assertEqual(report["odoo_doctor"]["top_fix_priorities"][0]["rule"], "duplicate-xml-id")
            rendered = scan_weeds.format_human(report)
            self.assertIn("[Odoo Doctor]", rendered)
            self.assertIn("overall_score: 82.5", rendered)
            self.assertIn("duplicate-xml-id", rendered)

    def test_scan_weeds_scope_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            (root / "mod_billing").mkdir()
            (root / "mod_other").mkdir()
            billing_file = root / "mod_billing" / "models.py"
            other_file = root / "mod_other" / "models.py"

            for idx in range(3):
                billing_file.write_text(
                    f"import requests\n# touch {idx}\nrequests.get('https://api.example.test/{idx}')\n",
                    encoding="utf-8",
                )
                other_file.write_text(
                    f"import requests\n# touch {idx}\nrequests.get('https://other.example.test/{idx}')\n",
                    encoding="utf-8",
                )
                _git(root, "add", "mod_billing/models.py", "mod_other/models.py")
                _git(root, "commit", "-m", f"touch {idx}")

            report = scan_weeds.scan_repository(root, commits=10, churn_threshold=3, scopes=("mod_billing",))
            self.assertEqual(report["files_scanned"], 1)
            self.assertEqual(report["scopes"], ["mod_billing"])
            self.assertTrue(report["findings"])
            self.assertTrue(all(f["file"].startswith("mod_billing/") for f in report["findings"]))
            self.assertEqual([h["file"] for h in report["churn_hotspots"]], ["mod_billing/models.py"])
            rendered = scan_weeds.format_human(report)
            self.assertIn("Scope: mod_billing", rendered)

            # Missing scope must scan 0 files rather than falling back to the whole repo
            missing_report = scan_weeds.scan_repository(root, commits=10, scopes=("does_not_exist",))
            self.assertEqual(missing_report["files_scanned"], 0)
            self.assertEqual(missing_report["findings"], [])
            self.assertEqual(missing_report["scopes"], [])
            self.assertTrue(any("Scope not found" in w for w in missing_report["warnings"]))

            # Escaping scope must be rejected with a warning and scan 0 files
            escaping_report = scan_weeds.scan_repository(root, commits=10, scopes=("../outside",))
            self.assertEqual(escaping_report["files_scanned"], 0)
            self.assertEqual(escaping_report["findings"], [])
            self.assertTrue(any("outside repo" in w for w in escaping_report["warnings"]))


class TestReplay(unittest.TestCase):
    def test_replay_proven_and_unproven_and_worktree_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)

            target = root / "app.py"
            target.write_text("import requests\nrequests.get('https://x.test')\n", encoding="utf-8")
            _git(root, "add", "app.py")
            _git(root, "commit", "-m", "buggy: missing timeout")

            # Fix commit + add check script
            target.write_text("import requests\nrequests.get('https://x.test', timeout=10)\n", encoding="utf-8")
            check_script = root / "check_timeout.py"
            check_script.write_text(
                "import sys\nfrom pathlib import Path\n"
                "txt = Path('app.py').read_text()\n"
                "sys.exit(0 if 'timeout=' in txt else 1)\n",
                encoding="utf-8",
            )
            _git(root, "add", "app.py", "check_timeout.py")
            _git(root, "commit", "-m", "fix: add timeout and check")

            # Proven case: check fails on buggy commit (HEAD^) and passes on HEAD
            rc_proven = replay.main(
                [
                    "--repo",
                    str(root),
                    "--before-fix",
                    "HEAD",
                    "--copy",
                    "check_timeout.py",
                    "--cmd",
                    f"{sys.executable} check_timeout.py",
                    "--check-current",
                ]
            )
            self.assertEqual(rc_proven, 0)

            # Unproven case: a check that always returns 0 fails to catch the bug
            rc_unproven = replay.main(
                [
                    "--repo",
                    str(root),
                    "--before-fix",
                    "HEAD",
                    "--cmd",
                    f"{sys.executable} -c 'import sys; sys.exit(0)'",
                ]
            )
            self.assertEqual(rc_unproven, 1)

            # Fixture-verified proactive mode (injects failing fixture into temp worktree and runs same --cmd)
            bad_fixture = root / "fixture_bad.py"
            bad_fixture.write_text("import requests\nrequests.get('https://x.test')\n", encoding="utf-8")
            rc_fixture = replay.main(
                [
                    "--repo",
                    str(root),
                    "--fixture-fail",
                    f"{bad_fixture}:app.py",
                    "--cmd",
                    f"{sys.executable} check_timeout.py",
                ]
            )
            self.assertEqual(rc_fixture, 0)

            # Command not found (exit 127) must be treated as tool error (exit 2), never PROVEN
            rc_not_found = replay.main(
                [
                    "--repo",
                    str(root),
                    "--before-fix",
                    "HEAD",
                    "--cmd",
                    "definitely_missing_binary_xyz_123",
                ]
            )
            self.assertEqual(rc_not_found, 2)

            # Verify no stray git worktrees remain
            wt_list = _git(root, "worktree", "list", "--porcelain")
            self.assertEqual(wt_list.count("worktree "), 1)


class TestRatchet(unittest.TestCase):
    def test_should_ratchet_init_and_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            findings_path = root / "scan.json"
            baseline_path = root / "baseline.json"

            small = [{"file": "a.py", "line": 1, "rule": "orm-sudo-unexplained", "detail": "x"}]
            findings_path.write_text(json.dumps({"findings": small}), encoding="utf-8")
            self.assertEqual(
                ratchet.main(["should-ratchet", "--input", str(findings_path), "--max-fix", "15"]),
                1,
            )

            large = [
                {"file": f"f{i}.py", "line": 1, "rule": "orm-sudo-unexplained", "detail": "x"}
                for i in range(16)
            ]
            findings_path.write_text(json.dumps({"findings": large}), encoding="utf-8")
            self.assertEqual(
                ratchet.main(["should-ratchet", "--input", str(findings_path), "--max-fix", "15"]),
                0,
            )

            self.assertEqual(
                ratchet.main(["init", "--input", str(findings_path), "--baseline", str(baseline_path)]),
                0,
            )

            # Cleanup 1 violation -> PASS
            reduced = large[:-1]
            findings_path.write_text(json.dumps({"findings": reduced}), encoding="utf-8")
            self.assertEqual(
                ratchet.main(["check", "--input", str(findings_path), "--baseline", str(baseline_path)]),
                0,
            )

            # Add new violation -> FAIL
            regressed = large + [{"file": "new.py", "line": 5, "rule": "orm-sudo-unexplained", "detail": "y"}]
            findings_path.write_text(json.dumps({"findings": regressed}), encoding="utf-8")
            self.assertEqual(
                ratchet.main(["check", "--input", str(findings_path), "--baseline", str(baseline_path)]),
                1,
            )


class TestGuardPatch(unittest.TestCase):
    def test_blocks_protected_paths_suppressions_and_test_weakening(self) -> None:
        bad_diff = """diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml
--- a/.github/workflows/ci.yml
+++ b/.github/workflows/ci.yml
@@ -1,2 +1,3 @@
 name: CI
+# touched
diff --git a/models/order.py b/models/order.py
--- a/models/order.py
+++ b/models/order.py
@@ -1,2 +1,4 @@
 x = 1  # noqa
+y = 2  # noqa
+z = 3  # pylint: disable=broad-except
diff --git a/tests/test_order.py b/tests/test_order.py
--- a/tests/test_order.py
+++ b/tests/test_order.py
@@ -1,4 +1,2 @@
-def test_important():
-    assert True
+# removed test
"""
        res = guard_patch.evaluate_diff(bad_diff)
        self.assertFalse(res["clean"])
        rules = {v["rule"] for v in res["violations"]}
        self.assertIn("guard-protected-path", rules)
        self.assertIn("guard-no-blanket-suppression", rules)
        self.assertIn("guard-no-test-weakening", rules)

    def test_allows_clean_guardrail_and_init_noqa_f401(self) -> None:
        good_diff = """diff --git a/__init__.py b/__init__.py
--- a/__init__.py
+++ b/__init__.py
@@ -1 +1,2 @@
 from . import models  # noqa: F401
+from . import wizard  # noqa: F401
diff --git a/.github/scripts/check_custom.py b/.github/scripts/check_custom.py
--- /dev/null
+++ b/.github/scripts/check_custom.py
@@ -0,0 +1,2 @@
+def check():
+    return True
diff --git a/.garden/baseline.json b/.garden/baseline.json
--- /dev/null
+++ b/.garden/baseline.json
@@ -0,0 +1 @@
+{"version": 1, "counts": {}}
"""
        res_blocked_baseline = guard_patch.evaluate_diff(good_diff, allow_baseline=False)
        self.assertFalse(res_blocked_baseline["clean"])

        res_clean = guard_patch.evaluate_diff(good_diff, allow_baseline=True)
        self.assertTrue(res_clean["clean"], msg=f"Unexpected violations: {res_clean['violations']}")

    def test_blocks_lint_config_and_precommit_weakening(self) -> None:
        weak_lint_diff = """diff --git a/.pylintrc b/.pylintrc
--- a/.pylintrc
+++ b/.pylintrc
@@ -1,3 +1,4 @@
 [MESSAGES CONTROL]
 disable=missing-docstring,
+    broad-exception-caught,
diff --git a/.flake8 b/.flake8
--- a/.flake8
+++ b/.flake8
@@ -1,2 +1,3 @@
 [flake8]
+extend-ignore = E501
diff --git a/.pre-commit-config.yaml b/.pre-commit-config.yaml
--- a/.pre-commit-config.yaml
+++ b/.pre-commit-config.yaml
@@ -1,4 +1,4 @@
 repos:
   - repo: https://github.com/pycqa/flake8
     - id: flake8
+      exclude: ^omni_.*$
"""
        res = guard_patch.evaluate_diff(weak_lint_diff)
        self.assertFalse(res["clean"])
        lint_violations = [v for v in res["violations"] if v["rule"] == "guard-no-lint-weakening"]
        self.assertEqual(len(lint_violations), 3)

        # Even with --allow-lint-config, adding extend-ignore / disable= lines is blocked
        res_allow = guard_patch.evaluate_diff(weak_lint_diff, allow_lint_config=True)
        self.assertFalse(res_allow["clean"])
        self.assertIn(".flake8", {v["file"] for v in res_allow["violations"]})


class TestScanNoiseAndWatchlist(unittest.TestCase):
    def _scan(self, code: str) -> list[dict]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            (root / "m.py").write_text(code, encoding="utf-8")
            return scan_weeds.scan_repository(root)["findings"]

    def test_empty_browse_and_explained_sudo_not_flagged(self) -> None:
        ok = self._scan(
            "class A:\n"
            "    def f(self, ids):\n"
            "        for i in ids:\n"
            "            x = self.browse()\n"
            "        y = self.env['m'].sudo()._read_group(  # cron has no user\n"
            "            [], [])\n"
            "        # reason: portal user cannot read it\n"
            "        z = (\n"
            "            self.env['m']\n"
            "            .sudo()\n"
            "            .search([])\n"
            "        )\n"
            "    def g(self):\n"
            "        \"\"\"Runs via sudo because the cron has no user.\"\"\"\n"
            "        return self.env['m'].sudo().search([])\n"
        )
        self.assertEqual([f["rule"] for f in ok], [])

    def test_unexplained_sudo_and_browse_with_ids_still_flagged(self) -> None:
        bad = self._scan(
            "class A:\n"
            "    def f(self, ids):\n"
            "        for i in ids:\n"
            "            x = self.browse(i)\n"
            "        y = self.env['m'].sudo().search([])\n"
        )
        self.assertEqual(sorted(f["rule"] for f in bad), ["orm-n-plus-one", "orm-sudo-unexplained"])

    def test_watchlist_counts_runs_not_reruns(self) -> None:
        report = {"summary": {"by_rule": {"orm-sudo-unexplained": 5}}}
        with tempfile.TemporaryDirectory() as tmp:
            wl = Path(tmp) / "state" / "r.tsv"
            scan_weeds.update_watchlist(wl, report, today="2026-12-08")
            scan_weeds.update_watchlist(wl, report, today="2026-12-08")  # same day: no double count
            rows = scan_weeds.update_watchlist(wl, report, today="2026-12-15")
            self.assertEqual(rows, [("orm-sudo-unexplained", 2, "2026-12-15", "findings=5")])


if __name__ == "__main__":
    unittest.main()
