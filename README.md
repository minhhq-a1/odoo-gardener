# odoo-gardener

[![Tests](https://github.com/minhhq-a1/odoo-gardener/actions/workflows/test.yml/badge.svg)](https://github.com/minhhq-a1/odoo-gardener/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

An AI agent skill (`SKILL.md` standard) for periodic codebase gardening on **Odoo 20 / Python** repositories.

Instead of letting `AGENTS.md` or `CLAUDE.md` grow into walls of prose instructions that agents ignore, `odoo-gardener` scans git churn hotspots and Odoo-specific anti-patterns ("weeds"), turns recurring issues into **deterministic guardrails** (shared helpers, linter/AST checks, regression tests), proves each check against real git history, and supports three modes: a read-only weekly report (`dry-run`), a deep 8-area agent-proofing audit (`audit`), or one small verified Draft PR per weed class (`draft-pr`).

## Features

- **Zero external Python dependencies**: All scripts use Python **3.9+** standard library only (`ast`, `tokenize`, `subprocess`, `unittest`).
- **11 Odoo 20 & Python rules across 4 categories** ([`scripts/scan_weeds.py`](scripts/scan_weeds.py)):
  - **ORM & Multi-company**: `orm-n-plus-one`, `orm-sudo-unexplained`, `orm-missing-super`, `orm-search-no-company` (with AST prefix-polish domain parsing)
  - **Security & Real Data**: `sec-http-no-timeout`, `sec-logger-secret`
  - **Comments & Suppressions**: `sec-bad-suppression`, `comment-unexplained-workaround`
  - **Community & Odoo 20 Compatibility**: `compat-ee-depends`, `compat-untranslated-error`, `compat-overmocked-test`
- **Churn hotspot detection**: Flags files touched in $\ge 3$ of the last 20 commits (configurable).
- **Replay proof gate ([`scripts/replay.py`](scripts/replay.py))**: Runs your new check in a temporary git worktree against a buggy historical commit (`--before-fix`) or failing fixture (`--fixture-fail`) and current HEAD (`--check-current`). Missing proof = `UNPROVEN` (no PR opened).
- **Ratchet baselines ([`scripts/ratchet.py`](scripts/ratchet.py))**: Automatically recommends a `.garden/baseline.json` ratchet when a new rule hits $>15$ violations or $>25$ files, blocking only new regressions without mass-editing legacy code.
- **Hard patch safety gate ([`scripts/guard_patch.py`](scripts/guard_patch.py))**: Blocks weakening existing tests/lint configs, adding bare suppressions, or modifying protected files (`.github/workflows/*`, lockfiles, `~/.agents/skills/*`).
- **Automated scheduling**: Includes a weekly Antigravity `/automation` prompt in [`SKILL.md`](SKILL.md) and a ready-to-use GitHub Actions workflow template at [`reference/github-actions-gardener.yml`](reference/github-actions-gardener.yml).

## Requirements

- Python 3.9+
- `git`
- `gh` CLI (only required for `draft-pr` mode)

## Installation

Clone directly into your agent skills directory (`~/.agents/skills/odoo-gardener`, compatible with Antigravity, Codex CLI, Claude Code, and Cursor):

```bash
git clone https://github.com/minhhq-a1/odoo-gardener.git ~/.agents/skills/odoo-gardener
```

Verify the bundled scripts and tests:

```bash
python3 ~/.agents/skills/odoo-gardener/tests/test_scripts.py
```

## Quick Start

### 1. Run the deterministic scanner directly

```bash
python3 ~/.agents/skills/odoo-gardener/scripts/scan_weeds.py --repo /path/to/odoo-repo --commits 20
```

Machine-readable JSON with subsystem `--scope` and recurrence watchlist:

```bash
python3 ~/.agents/skills/odoo-gardener/scripts/scan_weeds.py \
  --repo /path/to/odoo-repo --scope omni_shopee_wallet --commits 20 --json \
  --watchlist ~/.agents/state/odoo-gardener/my-repo.tsv
```

### 2. Ask your coding agent to run a pass

- **Dry-run (read-only, default):**
  > Run `odoo-gardener` in `dry-run` mode on this repository and give me the top 1–2 guardrail recommendations. Do not modify files.
- **Deep Audit (read-only 8-area agent-proofing pass):**
  > Run `odoo-gardener` in `audit` mode (optionally narrowed to `--scope <subdir>`) and produce the baseline + prioritized roadmap without modifying files.
- **Draft PR mode (1 weed class = 1 small Draft PR):**
  > Run `odoo-gardener` in `draft-pr` mode on this repository for `<weed/rule>`. Prove it with `replay.py` and `guard_patch.py` before opening a Draft PR.

### 3. Weekly GitHub Actions automation

Copy [`reference/github-actions-gardener.yml`](reference/github-actions-gardener.yml) into your repository's `.github/workflows/odoo-gardener.yml`. The workflow separates the untrusted scan/agent stage from an independent verification gate (`guard_patch.py`, `replay.py`, repo lint/tests) before publishing any Draft PR.

## Works Great with Odoo Doctor

`odoo-gardener` pairs naturally with [Odoo Doctor](https://github.com/minhhq-a1/odoo-doctor) (0–100 module health scoring + 57 static/XML/security/upgrade rules):

1. **Correlate churn with health scores** (optional): pass `--odoo-doctor` when `odoo-doctor` is installed to merge `overall_score`, per-module scores, and top `fix_priorities` into your gardening scan:
   ```bash
   python3 ~/.agents/skills/odoo-gardener/scripts/scan_weeds.py \
     --repo /path/to/odoo-repo --commits 20 --odoo-doctor
   ```
2. **Promote recurring weeds into `odoo-doctor` custom rules**: scaffold a plugin with `odoo-doctor rules new <slug>` (`odoo_doctor.plugin_api` v1) as a Tier 2 guardrail, then prove it catches past bugs with `scripts/replay.py`.

## Repository Layout

```text
odoo-gardener/
├── SKILL.md                                  # Agent workflow & safety rules
├── README.md
├── LICENSE
├── reference/
│   ├── odoo-weeds.md                         # 11 rules, exceptions, ladder & .garden/rules.md schema
│   ├── audit-framework.md                    # 8-area deep agent-proofing audit methodology
│   └── github-actions-gardener.yml           # 3-stage GitHub Actions workflow template
├── scripts/
│   ├── scan_weeds.py                         # AST + token + git churn scanner (--scope supported)
│   ├── replay.py                             # Worktree historical replay & fixture prover
│   ├── ratchet.py                            # Baseline lock & regression checker
│   └── guard_patch.py                        # Diff safety gate before PR creation
└── tests/
    └── test_scripts.py                       # Stdlib unit test suite (11 tests)
```

## Credits & License

Inspired by codebase gardening workflows by Lauren Tan ([@poteto](https://x.com/poteto)), [subsy/gardener](https://github.com/subsy/gardener), and [modernEngineer](https://modernengineer.dev/vi/library/codebase-gardener), purpose-built with deterministic Python tooling for Odoo 20 repositories.

Licensed under the [MIT License](LICENSE).
