#!/usr/bin/env python3
"""Ratchet baseline manager for gradual cleanup of legacy codebase weeds.

Uses only Python 3.9+ standard library.
Subcommands:
  should-ratchet  Decide if findings exceed thresholds (--max-fix, --max-files)
  init            Write a baseline JSON file from current findings
  check           Verify no file::rule violation count increased over baseline
"""

from __future__ import annotations

import argparse
import collections
import json
import sys
from pathlib import Path
from typing import Any


def load_findings(path: Path, rules_filter: set[str] | None = None) -> list[dict[str, Any]]:
    """Load findings from either scan_weeds.py --json output or a plain list."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and "findings" in data:
        items = data["findings"]
    elif isinstance(data, list):
        items = data
    else:
        raise ValueError(f"Unsupported findings format in {path}")

    findings: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict) or "file" not in item or "rule" not in item:
            raise ValueError(f"Invalid finding entry in {path}: {item!r}")
        if rules_filter and item["rule"] not in rules_filter:
            continue
        findings.append(item)
    return findings


def count_by_key(findings: list[dict[str, Any]]) -> dict[str, int]:
    counter: collections.Counter[str] = collections.Counter()
    for item in findings:
        key = f"{item['file']}::{item['rule']}"
        counter[key] += 1
    return dict(sorted(counter.items()))


def cmd_should_ratchet(args: argparse.Namespace) -> int:
    rules_filter = {r.strip() for r in args.rules.split(",") if r.strip()} if args.rules else None
    findings = load_findings(Path(args.input), rules_filter)
    total = len(findings)
    files = len({f["file"] for f in findings})
    recommended = total > args.max_fix or files > args.max_files

    payload = {
        "ratchet_recommended": recommended,
        "total_violations": total,
        "affected_files": files,
        "max_fix": args.max_fix,
        "max_files": args.max_files,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        verdict = "RATCHET RECOMMENDED" if recommended else "DIRECT FIX OK"
        print(
            f"{verdict}: {total} violations across {files} files "
            f"(thresholds: max_fix={args.max_fix}, max_files={args.max_files})"
        )
    return 0 if recommended else 1


def cmd_init(args: argparse.Namespace) -> int:
    rules_filter = {r.strip() for r in args.rules.split(",") if r.strip()} if args.rules else None
    findings = load_findings(Path(args.input), rules_filter)
    counts = count_by_key(findings)
    tracked_rules = sorted(rules_filter) if rules_filter else sorted({f["rule"] for f in findings})

    baseline = {
        "version": 1,
        "rules": tracked_rules,
        "total": sum(counts.values()),
        "counts": counts,
    }
    out_path = Path(args.baseline)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(baseline, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if args.json:
        print(json.dumps(baseline, indent=2, ensure_ascii=False))
    else:
        print(
            f"Initialized ratchet baseline at {out_path} "
            f"({baseline['total']} violations across {len(counts)} file::rule entries)"
        )
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))
    tracked_rules = set(baseline.get("rules") or [])
    base_counts: dict[str, int] = baseline.get("counts") or {}

    findings = load_findings(Path(args.input), tracked_rules or None)
    cur_counts = count_by_key(findings)

    regressions: list[dict[str, Any]] = []
    improvements: list[dict[str, Any]] = []

    all_keys = sorted(set(base_counts) | set(cur_counts))
    for key in all_keys:
        old = base_counts.get(key, 0)
        new = cur_counts.get(key, 0)
        if new > old:
            regressions.append({"key": key, "baseline": old, "current": new, "delta": new - old})
        elif new < old:
            improvements.append({"key": key, "baseline": old, "current": new, "delta": old - new})

    cleaned = sum(i["delta"] for i in improvements)
    added = sum(r["delta"] for r in regressions)
    passed = len(regressions) == 0

    payload = {
        "passed": passed,
        "baseline_total": sum(base_counts.values()),
        "current_total": sum(cur_counts.values()),
        "cleaned_violations": cleaned,
        "new_violations": added,
        "regressions": regressions,
        "improvements": improvements,
    }

    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        status = "PASS" if passed else "FAIL"
        print(
            f"Ratchet {status}: baseline={payload['baseline_total']}, "
            f"current={payload['current_total']} (cleaned={cleaned}, new={added})"
        )
        for reg in regressions:
            print(f"  + REGRESSION {reg['key']}: {reg['baseline']} -> {reg['current']} (+{reg['delta']})")
        for imp in improvements[:10]:
            print(f"  - CLEANED    {imp['key']}: {imp['baseline']} -> {imp['current']} (-{imp['delta']})")

    return 0 if passed else 1


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Manage ratchet baselines for codebase weeds.")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_should = sub.add_parser("should-ratchet", help="Check if violation volume warrants a ratchet")
    p_should.add_argument("--input", required=True, help="Path to scan_weeds.py --json output")
    p_should.add_argument("--max-fix", type=int, default=15, help="Max violations for direct fix (default: 15)")
    p_should.add_argument("--max-files", type=int, default=25, help="Max files for direct fix (default: 25)")
    p_should.add_argument("--rules", default="", help="Comma-separated rule IDs to filter")
    p_should.add_argument("--json", action="store_true", help="Output JSON")

    p_init = sub.add_parser("init", help="Create baseline JSON from current findings")
    p_init.add_argument("--input", required=True, help="Path to scan_weeds.py --json output")
    p_init.add_argument("--baseline", required=True, help="Output baseline JSON path")
    p_init.add_argument("--rules", default="", help="Comma-separated rule IDs to track")
    p_init.add_argument("--json", action="store_true", help="Output JSON")

    p_check = sub.add_parser("check", help="Check current findings against baseline")
    p_check.add_argument("--input", required=True, help="Path to scan_weeds.py --json output")
    p_check.add_argument("--baseline", required=True, help="Baseline JSON path")
    p_check.add_argument("--json", action="store_true", help="Output JSON")

    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.subcommand == "should-ratchet":
            return cmd_should_ratchet(args)
        if args.subcommand == "init":
            return cmd_init(args)
        if args.subcommand == "check":
            return cmd_check(args)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Ratchet error: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
