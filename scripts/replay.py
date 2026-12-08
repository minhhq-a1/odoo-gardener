#!/usr/bin/env python3
"""Prove a newly proposed guardrail catches a real historical bug in an isolated git worktree.

Uses only Python 3.9+ standard library.
Exit codes:
  0 = PROVEN (check failed on buggy commit, and passed on current repo if --check-current)
  1 = UNPROVEN (check failed to catch the historical bug, or failed on current repo)
  2 = Tool, git, or argument error
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


def _run(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)


def _resolve_target_commit(repo: Path, commit: str | None, before_fix: str | None) -> str:
    rev = f"{before_fix}^" if before_fix else commit
    if not rev:
        raise ValueError("Must provide --commit or --before-fix")
    proc = _run(["git", "rev-parse", "--verify", f"{rev}^{{commit}}"], repo)
    if proc.returncode != 0:
        raise RuntimeError(f"Unable to resolve commit '{rev}': {proc.stderr.strip()}")
    return proc.stdout.strip()


def _copy_overlays(repo: Path, worktree: Path, copy_paths: list[str]) -> list[str]:
    copied: list[str] = []
    repo_resolved = repo.resolve()
    worktree_resolved = worktree.resolve()

    for rel_str in copy_paths:
        rel_path = Path(rel_str)
        if rel_path.is_absolute():
            raise ValueError(f"--copy path must be relative to repo: {rel_str}")
        src = (repo_resolved / rel_path).resolve()
        try:
            src.relative_to(repo_resolved)
        except ValueError as exc:
            raise ValueError(f"--copy path escapes repository: {rel_str}") from exc
        if not src.exists():
            raise FileNotFoundError(f"--copy source not found: {rel_str}")

        dst = (worktree_resolved / rel_path).resolve()
        try:
            dst.relative_to(worktree_resolved)
        except ValueError as exc:
            raise ValueError(f"--copy destination escapes worktree: {rel_str}") from exc

        if src.is_dir():
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(src, dst)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        copied.append(rel_path.as_posix())
    return copied


def _run_shell_cmd(shell_cmd: str, cwd: Path, timeout: int) -> tuple[int, str]:
    proc = subprocess.run(
        shell_cmd,
        cwd=cwd,
        shell=True,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    combined = (proc.stdout + "\n" + proc.stderr).strip()
    tail = "\n".join(combined.splitlines()[-15:]) if combined else ""
    if proc.returncode in (126, 127):
        raise RuntimeError(f"Command failed to execute (exit {proc.returncode}): {tail or shell_cmd}")
    return proc.returncode, tail


def run_replay(
    repo: Path,
    target_commit: str,
    cmd: str,
    copy_paths: list[str],
    check_current: bool,
    timeout: int,
) -> dict[str, Any]:
    """Execute replay proof in an isolated temporary git worktree."""
    tmp_parent = Path(tempfile.mkdtemp(prefix="odoo-gardener-replay-"))
    worktree_dir = tmp_parent / "wt"

    try:
        add_proc = _run(
            ["git", "worktree", "add", "--detach", str(worktree_dir), target_commit],
            repo,
        )
        if add_proc.returncode != 0:
            raise RuntimeError(f"git worktree add failed: {add_proc.stderr.strip()}")

        copied = _copy_overlays(repo, worktree_dir, copy_paths)
        bug_rc, bug_output = _run_shell_cmd(cmd, worktree_dir, timeout)
    finally:
        if worktree_dir.exists():
            _run(["git", "worktree", "remove", "--force", str(worktree_dir)], repo)
        shutil.rmtree(tmp_parent, ignore_errors=True)
        _run(["git", "worktree", "prune"], repo)

    current_rc: int | None = None
    current_output = ""
    if check_current:
        current_rc, current_output = _run_shell_cmd(cmd, repo, timeout)

    caught_bug = bug_rc != 0
    current_ok = (not check_current) or (current_rc == 0)
    proven = caught_bug and current_ok

    return {
        "status": "PROVEN" if proven else "UNPROVEN",
        "proven": proven,
        "target_commit": target_commit,
        "copied": copied,
        "bug_commit_exit_code": bug_rc,
        "bug_commit_output_tail": bug_output,
        "check_current": check_current,
        "current_exit_code": current_rc,
        "current_output_tail": current_output,
    }


def _parse_fixture_spec(repo: Path, spec: str) -> tuple[Path, Path]:
    """Parse '<src>' or '<src>:<dest_rel>' into (src_path, dest_rel_path)."""
    repo_resolved = repo.resolve()
    direct_path = Path(spec)
    if direct_path.exists():
        src = direct_path.resolve()
        dest_rel_str: str | None = None
    elif (repo_resolved / direct_path).exists():
        src = (repo_resolved / direct_path).resolve()
        dest_rel_str = None
    elif ":" in spec:
        src_part, dest_rel_str = spec.rsplit(":", 1)
        src_candidate = Path(src_part)
        src = src_candidate.resolve() if src_candidate.is_absolute() else (repo_resolved / src_candidate).resolve()
        if not src.exists():
            raise FileNotFoundError(f"--fixture-fail source not found: {src_part}")
    else:
        raise FileNotFoundError(f"--fixture-fail source not found: {spec}")

    if dest_rel_str is not None:
        dest_rel = Path(dest_rel_str)
        if dest_rel.is_absolute():
            raise ValueError(f"--fixture-fail destination must be relative to repo: {dest_rel_str}")
    else:
        try:
            dest_rel = src.relative_to(repo_resolved)
        except ValueError:
            dest_rel = Path(src.name)

    return src, dest_rel


def run_fixture_verification(
    repo: Path,
    cmd: str,
    fixture_spec: str,
    copy_paths: list[str],
    timeout: int,
) -> dict[str, Any]:
    """Inject a failing fixture into a temp HEAD worktree and run the exact same --cmd."""
    head_proc = _run(["git", "rev-parse", "--verify", "HEAD^{commit}"], repo)
    if head_proc.returncode != 0:
        raise RuntimeError(f"Unable to resolve HEAD: {head_proc.stderr.strip()}")
    head_commit = head_proc.stdout.strip()

    src_fixture, dest_rel = _parse_fixture_spec(repo, fixture_spec)
    tmp_parent = Path(tempfile.mkdtemp(prefix="odoo-gardener-fixture-"))
    worktree_dir = tmp_parent / "wt"

    try:
        add_proc = _run(
            ["git", "worktree", "add", "--detach", str(worktree_dir), head_commit],
            repo,
        )
        if add_proc.returncode != 0:
            raise RuntimeError(f"git worktree add failed: {add_proc.stderr.strip()}")

        copied = _copy_overlays(repo, worktree_dir, copy_paths)

        worktree_resolved = worktree_dir.resolve()
        dst_fixture = (worktree_resolved / dest_rel).resolve()
        try:
            dst_fixture.relative_to(worktree_resolved)
        except ValueError as exc:
            raise ValueError(f"--fixture-fail destination escapes worktree: {dest_rel}") from exc

        if src_fixture.is_dir():
            if dst_fixture.exists():
                shutil.rmtree(dst_fixture)
            shutil.copytree(src_fixture, dst_fixture)
        else:
            dst_fixture.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_fixture, dst_fixture)

        fail_rc, fail_output = _run_shell_cmd(cmd, worktree_dir, timeout)
    finally:
        if worktree_dir.exists():
            _run(["git", "worktree", "remove", "--force", str(worktree_dir)], repo)
        shutil.rmtree(tmp_parent, ignore_errors=True)
        _run(["git", "worktree", "prune"], repo)

    current_rc, current_output = _run_shell_cmd(cmd, repo, timeout)
    verified = (fail_rc != 0) and (current_rc == 0)
    return {
        "status": "FIXTURE_VERIFIED" if verified else "UNPROVEN",
        "proven": verified,
        "mode": "fixture",
        "target_commit": None,
        "fixture_dest": dest_rel.as_posix(),
        "copied": copied,
        "bug_commit_exit_code": fail_rc,
        "bug_commit_output_tail": fail_output,
        "check_current": True,
        "current_exit_code": current_rc,
        "current_output_tail": current_output,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Prove a guardrail check catches a historical bug in a temporary git worktree."
    )
    parser.add_argument("--repo", default=".", help="Repository path (default: .)")
    rev_group = parser.add_mutually_exclusive_group(required=True)
    rev_group.add_argument("--commit", help="Historical buggy commit SHA/ref")
    rev_group.add_argument("--before-fix", help="Fix commit SHA/ref; replays against <fix>^")
    rev_group.add_argument(
        "--fixture-fail",
        help="Path to a failing fixture file (or <src>:<dest_rel>) injected into a temp worktree before running --cmd",
    )
    parser.add_argument("--cmd", required=True, help="Shell command for the check")
    parser.add_argument(
        "--copy",
        action="append",
        default=[],
        help="Relative file/dir from current repo to overlay into the temp worktree (repeatable)",
    )
    parser.add_argument(
        "--check-current",
        action="store_true",
        help="Also verify the check passes (exit 0) on the current repository",
    )
    parser.add_argument("--timeout", type=int, default=120, help="Command timeout in seconds (default: 120)")
    parser.add_argument("--json", action="store_true", help="Output JSON")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        print(f"Error: repository directory not found: {repo}", file=sys.stderr)
        return 2

    try:
        if args.fixture_fail:
            result = run_fixture_verification(
                repo=repo,
                cmd=args.cmd,
                fixture_spec=args.fixture_fail,
                copy_paths=args.copy,
                timeout=args.timeout,
            )
        else:
            target_commit = _resolve_target_commit(repo, args.commit, args.before_fix)
            result = run_replay(
                repo=repo,
                target_commit=target_commit,
                cmd=args.cmd,
                copy_paths=args.copy,
                check_current=args.check_current,
                timeout=args.timeout,
            )
    except (ValueError, FileNotFoundError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"Replay error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        is_fixture = result.get("mode") == "fixture"
        target_label = (
            f"target commit {result['target_commit'][:12]}"
            if result["target_commit"]
            else f"proactive fixture ({result.get('fixture_dest')})"
        )
        print(f"Replay status: {result['status']} ({target_label})")
        fail_label = "Fixture fail exit code" if is_fixture else "Buggy commit exit code"
        print(f"  {fail_label:23s}: {result['bug_commit_exit_code']} (expected != 0)")
        if result["check_current"]:
            print(f"  Current repo exit code : {result['current_exit_code']} (expected == 0)")
        if result["copied"]:
            print(f"  Overlayed files        : {', '.join(result['copied'])}")

    return 0 if result["proven"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
