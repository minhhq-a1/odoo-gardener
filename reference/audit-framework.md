# Odoo 20 Deep Audit Framework (`audit` Mode)

Use this framework when running `odoo-gardener` in read-only **`audit`** mode to make an Odoo 20 / Python repository harder for AI coding agents to break.

## Strict Boundaries

1. **Stay inside the target repository:** Never read or modify unrelated user configuration files under `~/` (other than the explicit `--watchlist` path under `~/.agents/state/odoo-gardener/` when scanning).
2. **Never read secrets:** Never open `.env` or credential/secret files. Inspect `.env.example` or repo metadata only.
3. **Read-only by default:** Never modify repository files during an `audit` run until the user approves which roadmap items to implement.
4. **Honesty in reporting:** Cite only `file:line`, commit SHAs, and command timings directly observed in this run. State clearly what was skipped or unverified.

---

## Step 1 — Establish Baseline & Gather Evidence First

Before recommending new tools or rules:

1. **Inventory existing repo protections:** Inspect addon layout, linter configs (`.pre-commit-config.yaml`, `.pylintrc`, `.flake8`), CI workflows (`.github/workflows/*`), repo scripts (`.github/scripts/*`), and project-owned agent docs (`AGENTS.md`, `CLAUDE.md`, subfolder rules, non-vendor skills).
2. **Measure safe fast checks:** Run read-only repo scripts/linters (without mutating files or pushing) and record exact commands, exit codes, elapsed times, and output line counts to see how noisy errors are for agents.
3. **Run the deterministic scanner:** Narrow with `--scope <subdir>` (repeatable) if auditing a single subsystem:
   ```bash
   python3 ~/.agents/skills/odoo-gardener/scripts/scan_weeds.py --repo . --commits 40 [--scope <subdir>]
   ```
4. **Inspect git history:** Check recent fix/revert commits (`git log -n 60 --oneline`) and high-churn files to anchor every recommendation in real historical failures rather than theory.

Do **not** recommend guardrails that the repo's CI, pre-commit hooks, or scripts already enforce unless an existing check has a concrete blind spot.

---

## Step 2 — Evaluate Across 8 Areas

For any area whose engineering cost exceeds its value given the repository's size and risk profile, explicitly mark it **`"Not warranted"`** with a one-line reason instead of inventing work.

| # | Area | What to Inspect in an Odoo 20 Repo |
|---|---|---|
| 1 | **Codebase shape** | Unclear addon boundaries; weak/leaky types or representable illegal states (unvalidated dicts, stringly-typed flags/context keys, forgeable internal grants); duplicate helpers or legacy patterns agents copy by mistake. |
| 2 | **Static analysis** | Architecture rules (e.g., Community-only `depends`, core not importing connectors), manifest checks, HTTP timeout, or Odoo conventions currently enforced only in prose that can become deterministic AST/lint checks with actionable `path:line` error messages. |
| 3 | **Testing** | Mock density (`patch`/`MagicMock` counts bypassing real ORM/SQL/ACL); critical cross-module E2E flows missing real-ORM integration tests; targeted spots where API contract tests, Hypothesis property tests (financial/balance conservation), or mutation testing pay off. |
| 4 | **Formal verification / invariants** | High-risk state machines (escrow/COD/return/refund/sync), PostgreSQL locking (`FOR UPDATE`, `NOWAIT`, idempotency), privilege boundaries (`sudo()`, technical users), and ledger invariants. Explicitly judge whether full TLA+/Z3 is **`"Not warranted"`** (usually true when PostgreSQL/Odoo ORM/rounding semantics matter — prefer executable contracts + Hypothesis + 2-cursor DB tests). |
| 5 | **Runtime correctness** | Boundary validation on webhooks and external API responses (paginated envelope, cursor advancement on malformed payloads, missing amounts); stale/out-of-order event handling; non-deterministic time (`datetime.now`); retry/backoff and observability gaps. |
| 6 | **Feedback loops** | Measured local check latency vs CI; "works on my machine" gaps (CI tools absent locally); synthetic merge-SHA vs PR-head confusion; whether error output is concise and tells an agent what to fix without wasting context. |
| 7 | **Agent instructions** | Audit only project-owned `AGENTS.md` / `CLAUDE.md` / subfolder docs. Classify rules into: **(a)** promote to lint/type/test/AST check, **(b)** enforce via repo hooks / CI / subfolder `AGENTS.md`, **(c)** delete or fix stale/conflicting instructions, **(d)** small core genuinely needing model judgment (+ a minimal eval prompt idea to verify compliance). |
| 8 | **Historical failures** | Tie concrete `fix`/`revert` commits and churn hotspots from `git log` back to the exact check in Areas 1–7 that would have prevented them. |

---

## Step 3 — Audit Output Format

Keep the report scannable and strictly capped:

1. **Baseline & What Already Works** (5–8 bullets max): Stack, measured local check commands/timings, existing CI/pre-commit/security strengths, and areas marked `"Not warranted"`.
2. **Top Recommendations** (**cap at 8–12 highest-ROI items total**). For every item include:
   - **Evidence:** exact `file:line`, commit SHA, or measured command output
   - **Problem prevented:** specifically how it stops AI coding agents from introducing bugs
   - **Concrete tool or technique:** specific script, rule, contract, or test pattern
   - **Estimated effort:** `< 1h` | `half-day` | `1-2d` | `> 2d`
   - **Verification method:** exact command or test assertion that proves improvement
3. **Prioritized Roadmap** (ranked by reliability gain, token efficiency, and effort):
   - **1. Quick wins (`< 1h`)** — immediate reliability or token savings
   - **2. High-leverage foundations (`half-day`–`1-2d`)** — preventing recurring historical bug classes
   - **3. Defer / only if scaling** — items needing business sign-off or larger scale
4. **Limits & Unverified Scope:** Explicitly list what was skipped or not run (e.g., live Odoo DB tests, external/private reference checks, remote branch settings).
