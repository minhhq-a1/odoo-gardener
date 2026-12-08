#!/usr/bin/env python3
"""Hard safety gate run before opening any Draft PR from odoo-gardener.

Uses only Python 3.9+ standard library.
Exit codes:
  0 = CLEAN
  1 = BLOCKED (one or more safety rules violated)
  2 = Error reading git diff or file
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

PROTECTED_PATTERNS = (
    ".github/workflows/*",
    ".agents/skills/*",
    "poetry.lock",
    "package-lock.json",
    "uv.lock",
    "yarn.lock",
    "pnpm-lock.yaml",
)

BARE_NOQA_RE = re.compile(r"#\s*noqa\b(?!\s*:\s*[A-Za-z][A-Za-z0-9,\s-]*)")
NOQA_F401_RE = re.compile(r"#\s*noqa\s*:\s*F401\b")
PYLINT_BROAD_EXCEPT_RE = re.compile(
    r"#\s*pylint:\s*disable(?:-next|-line)?\s*=[^\n]*\b(?:broad-except|broad-exception-caught)\b"
)
BARE_TYPE_IGNORE_RE = re.compile(r"#\s*type:\s*ignore\b(?!\s*\[)")

LINT_CONFIG_FILES = {".pylintrc", ".flake8", "setup.cfg", "pyproject.toml", "ruff.toml"}
PYLINT_DISABLE_LINE_RE = re.compile(
    r"^\s*(?:disable|ignore|exclude|extend-ignore|extend-exclude|per-file-ignores)\s*[:=]"
)
PRECOMMIT_HOOK_ID_RE = re.compile(r"^\s*-\s*id\s*:")
PRECOMMIT_WEAKEN_RE = re.compile(r"^\s*(?:exclude|args)\s*:")
DEF_TEST_RE = re.compile(r"^\s*(?:async\s+)?def\s+(test_[A-Za-z0-9_]+)\s*\(")
ASSERT_RE = re.compile(
    r"\bassert(?:Equal|NotEqual|True|False|Raises|In|NotIn|IsNone|IsNotNone|CountEqual|AlmostEqual)?\b"
)


def _is_test_file(path_str: str) -> bool:
    p = Path(path_str)
    return (
        "tests" in p.parts
        or "test" in p.parts
        or p.name.startswith("test_")
        or p.name.endswith("_test.py")
    )


def _is_protected(path_str: str, allow_baseline: bool, allow_docs: bool) -> bool:
    if path_str == ".garden/baseline.json":
        return not allow_baseline
    if path_str in {"AGENTS.md", "CLAUDE.md"}:
        return not allow_docs
    return any(fnmatch.fnmatch(path_str, pat) for pat in PROTECTED_PATTERNS)


def parse_unified_diff(diff_text: str) -> dict[str, dict[str, list[str]]]:
    """Parse unified git diff into {path: {'added': [...], 'removed': [...]}}."""
    files: dict[str, dict[str, list[str]]] = {}
    current: str | None = None
    in_header = False

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            current = None
            in_header = True
            continue
        if line.startswith("@@"):
            in_header = False
            continue
        if not in_header and current is None and (line.startswith("--- ") or line.startswith("+++ ")):
            in_header = True
        if in_header and line.startswith("+++ "):
            name = line[4:].strip()
            if name != "/dev/null":
                current = name[2:] if name.startswith("b/") else name
                files.setdefault(current, {"added": [], "removed": []})
            continue
        if in_header and line.startswith("--- "):
            name = line[4:].strip()
            if name != "/dev/null" and current is None:
                old = name[2:] if name.startswith("a/") else name
                current = old
                files.setdefault(current, {"added": [], "removed": []})
            continue
        if in_header or current is None:
            continue
        if line.startswith("+"):
            files[current]["added"].append(line[1:])
        elif line.startswith("-"):
            files[current]["removed"].append(line[1:])
    return files


def evaluate_diff(
    diff_text: str,
    allow_baseline: bool = False,
    allow_docs: bool = False,
    allow_lint_config: bool = False,
    max_files: int = 25,
) -> dict[str, Any]:
    """Check parsed diff against all hard safety rules."""
    files = parse_unified_diff(diff_text)
    violations: list[dict[str, str]] = []

    if len(files) > max_files:
        violations.append(
            {
                "rule": "guard-max-files",
                "file": "<diff>",
                "detail": f"Diff touches {len(files)} files, exceeding limit of {max_files}.",
            }
        )

    for path_str, changes in sorted(files.items()):
        if _is_protected(path_str, allow_baseline=allow_baseline, allow_docs=allow_docs):
            violations.append(
                {
                    "rule": "guard-protected-path",
                    "file": path_str,
                    "detail": f"Modifications to protected path '{path_str}' are forbidden.",
                }
            )

        is_init = Path(path_str).name == "__init__.py"
        if path_str.endswith(".py"):
            for added_line in changes["added"]:
                if "#" not in added_line:
                    continue
                if is_init and NOQA_F401_RE.search(added_line):
                    continue
                if BARE_NOQA_RE.search(added_line):
                    violations.append(
                        {
                            "rule": "guard-no-blanket-suppression",
                            "file": path_str,
                            "detail": f"Added bare '# noqa': {added_line.strip()}",
                        }
                    )
                if PYLINT_BROAD_EXCEPT_RE.search(added_line):
                    violations.append(
                        {
                            "rule": "guard-no-blanket-suppression",
                            "file": path_str,
                            "detail": f"Added broad-except suppression: {added_line.strip()}",
                        }
                    )
                if BARE_TYPE_IGNORE_RE.search(added_line):
                    violations.append(
                        {
                            "rule": "guard-no-blanket-suppression",
                            "file": path_str,
                            "detail": f"Added bare '# type: ignore': {added_line.strip()}",
                        }
                    )

        if Path(path_str).name in LINT_CONFIG_FILES:
            if not allow_lint_config:
                violations.append(
                    {
                        "rule": "guard-no-lint-weakening",
                        "file": path_str,
                        "detail": (
                            f"Modifications to lint config '{path_str}' are blocked by default "
                            "(use --allow-lint-config if adding a stricter rule)."
                        ),
                    }
                )
            else:
                for added_line in changes["added"]:
                    if PYLINT_DISABLE_LINE_RE.match(added_line):
                        violations.append(
                            {
                                "rule": "guard-no-lint-weakening",
                                "file": path_str,
                                "detail": f"Modified lint disable/ignore config in '{path_str}': {added_line.strip()}",
                            }
                        )

        if path_str == ".pre-commit-config.yaml":
            removed_hooks = sum(1 for l in changes["removed"] if PRECOMMIT_HOOK_ID_RE.match(l))
            added_hooks = sum(1 for l in changes["added"] if PRECOMMIT_HOOK_ID_RE.match(l))
            if removed_hooks > added_hooks:
                violations.append(
                    {
                        "rule": "guard-no-lint-weakening",
                        "file": path_str,
                        "detail": f"Removed {removed_hooks} pre-commit hook(s) with only {added_hooks} added.",
                    }
                )
            for added_line in changes["added"]:
                if PRECOMMIT_WEAKEN_RE.match(added_line):
                    violations.append(
                        {
                            "rule": "guard-no-lint-weakening",
                            "file": path_str,
                            "detail": f"Added exclude/args modification in '.pre-commit-config.yaml': {added_line.strip()}",
                        }
                    )

        if path_str.endswith(".py") and _is_test_file(path_str):
            removed_tests = sum(1 for l in changes["removed"] if DEF_TEST_RE.match(l))
            added_tests = sum(1 for l in changes["added"] if DEF_TEST_RE.match(l))
            if removed_tests > added_tests:
                violations.append(
                    {
                        "rule": "guard-no-test-weakening",
                        "file": path_str,
                        "detail": (
                            f"Removed {removed_tests} test method(s) with only "
                            f"{added_tests} added."
                        ),
                    }
                )

            removed_asserts = sum(1 for l in changes["removed"] if ASSERT_RE.search(l))
            added_asserts = sum(1 for l in changes["added"] if ASSERT_RE.search(l))
            if removed_asserts > 0 and added_asserts == 0 and added_tests == 0:
                violations.append(
                    {
                        "rule": "guard-no-test-weakening",
                        "file": path_str,
                        "detail": (
                            f"Removed {removed_asserts} assertion(s) without adding replacement tests/assertions."
                        ),
                    }
                )

    return {
        "clean": len(violations) == 0,
        "files_touched": len(files),
        "violations": violations,
    }


def _load_diff_from_git(repo: Path, base: str | None, staged: bool) -> str:
    cmd = ["git", "diff", "--no-color"]
    if staged:
        cmd.append("--cached")
    else:
        cmd.append(f"{base or 'HEAD~1'}...HEAD")
    proc = subprocess.run(cmd, cwd=repo, capture_output=True, text=True)
    if proc.returncode != 0:
        # Fallback for single-ref diff when base is working-tree comparison
        if not staged:
            fallback = subprocess.run(
                ["git", "diff", "--no-color", base or "HEAD~1"],
                cwd=repo,
                capture_output=True,
                text=True,
            )
            if fallback.returncode == 0:
                return fallback.stdout
        raise RuntimeError(f"git diff failed: {proc.stderr.strip()}")
    return proc.stdout


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Safety gate verifying a guardrail patch does not weaken protections."
    )
    parser.add_argument("--repo", default=".", help="Repository path (default: .)")
    src_group = parser.add_mutually_exclusive_group()
    src_group.add_argument("--base", default=None, help="Git base ref (default: HEAD~1)")
    src_group.add_argument("--staged", action="store_true", help="Inspect staged changes")
    src_group.add_argument("--diff-file", help="Read unified diff from file")
    parser.add_argument(
        "--allow-baseline",
        action="store_true",
        help="Allow edits to .garden/baseline.json",
    )
    parser.add_argument(
        "--allow-docs",
        action="store_true",
        help="Allow edits to AGENTS.md / CLAUDE.md",
    )
    parser.add_argument(
        "--allow-lint-config",
        action="store_true",
        help="Allow edits to lint config files (still blocks disable=/ignore=/exclude= additions)",
    )
    parser.add_argument("--max-files", type=int, default=25, help="Max files allowed in patch (default: 25)")
    parser.add_argument("--json", action="store_true", help="Output JSON")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.diff_file:
            diff_text = Path(args.diff_file).read_text(encoding="utf-8")
        else:
            repo = Path(args.repo).resolve()
            if not repo.is_dir():
                raise FileNotFoundError(f"Repository directory not found: {repo}")
            diff_text = _load_diff_from_git(repo, args.base, args.staged)
    except (OSError, RuntimeError) as exc:
        print(f"Guard error: {exc}", file=sys.stderr)
        return 2

    result = evaluate_diff(
        diff_text,
        allow_baseline=args.allow_baseline,
        allow_docs=args.allow_docs,
        allow_lint_config=args.allow_lint_config,
        max_files=args.max_files,
    )
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        if result["clean"]:
            print(f"GUARD CLEAN: {result['files_touched']} file(s) checked, 0 violations.")
        else:
            print(f"GUARD BLOCKED: {len(result['violations'])} violation(s) found:")
            for v in result["violations"]:
                print(f"  - [{v['rule']}] {v['file']}: {v['detail']}")

    return 0 if result["clean"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
