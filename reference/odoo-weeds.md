# Odoo 20 Weed Reference & Escalation Ladder

Reference for all rule IDs in `scripts/scan_weeds.py`, valid Odoo 20 exceptions, the escalation ladder, and the `.garden/rules.md` tracking table.

## 1. Four Odoo 20 Weed Categories

| Category | Rule ID | Detection Signal | Valid Exceptions (Ignored) | Standard Fix / Recommended Guardrail |
|---|---|---|---|---|
| **ORM & Multi-company** | `orm-n-plus-one` | `search()`, `search_count()`, `browse()`, `read_group()`, `_read_group()` inside `for` / `while` | Empty `browse()` (empty recordset, no DB query), `re.search()`, polymorphic `env.get(rec.res_model).browse()`, files in `tests/` and `.github/scripts/` | Collect IDs before the loop and batch via `search([('id', 'in', ids)])` / prefetch; extract batch helper or add AST CI check |
| **ORM & Multi-company** | `orm-sudo-unexplained` | `.sudo()` without an explanatory `# ...` comment (inline, line immediately above, any line in the same multiline call, line above the statement, or `sudo` mentioned in the function header/docstring) | Files in `tests/` and `.github/scripts/` | Add a concise reason comment on `.sudo()` or replace with record rules / narrow-privilege helper |
| **ORM & Multi-company** | `orm-missing-super` | `create`, `write`, `unlink` on an Odoo Model (`models.Model`/`TransientModel`/`AbstractModel` or class with `_name`/`_inherit`) without calling `super()` | Files in `tests/` and `.github/scripts/` | Always call `super()` (enforce via Pylint-odoo or `.github/scripts/` AST check) |
| **ORM & Multi-company** | `orm-search-no-company` | `self.env['<model>'].sudo().search(...)` on `sale.order`, `account.move`, `stock.picking`, `stock.move`, `purchase.order` with a literal domain (parsed via AST prefix-polish) missing a company/store scope, using `!=`, or having an unscoped `\|` OR branch | Non-`sudo()` queries (protected by `ir.rule`), variable domains, `.with_company(...)`, top-level AND leaf on `company_id`, `store_id`, `shop_id` (including `*_company_id`/`*_store_id`/`*_shop_id` and dotted `*.<field>` paths) with `=`/`in` (or `\|` where every branch is scoped), files in `tests/` and `.github/scripts/` | Add `('company_id', '=', ...)` / `('store_id', '=', ...)` or wrap with `.with_company(...)` |
| **Security & Real Data** | `sec-http-no-timeout` | `requests.<verb>()` or `*session.<verb>()` without `timeout=` | Files in `tests/` | Pass an explicit `timeout=(connect, read)`; enforce via helper or Flake8/AST rule |
| **Security & Real Data** | `sec-logger-secret` | `_logger.<level>(...)` referencing variables/keys containing `token`, `secret`, `password`, `passwd`, `api_key`, `apikey`, `authorization`, `partner_key` | Static log strings with no variable interpolation, files in `tests/` | Mask or omit sensitive fields before logging; add log-output regression test |
| **Comments & Suppressions** | `sec-bad-suppression` | Bare `# noqa` (no error code), `pylint: disable=broad-except` / `broad-exception-caught`, bare `# type: ignore` (missing `[code]`) | `# noqa: F401` inside `__init__.py` | Pin specific error codes or remove the suppression and fix the root cause |
| **Comments & Suppressions** | `comment-unexplained-workaround` | `# HACK`, `# XXX`, `# WORKAROUND`, `# KLUDGE`, `# TEMP` comments lacking an explanation or issue/PR/URL reference | Explanation with $\ge 3$ meaningful words, issue/PR/URL ref (`#123`, `JIRA-123`, `https://...`), files in `tests/` | Document why the workaround exists, removal condition, and issue link — or delete it |
| **Community & Odoo 20** | `compat-ee-depends` | `depends` in `__manifest__.py` includes Enterprise modules (`sale_shopee`, `account_accountant`, `web_enterprise`, `stock_barcode`, etc.) | None (Community CI will fail) | Remove from `depends` and guard optional behavior via `'model.name' in self.env` |
| **Community & Odoo 20** | `compat-untranslated-error` | `UserError(...)` / `ValidationError(...)` using a bare string/f-string without `self.env._(...)`, `_(...)`, `_lt(...)`, or `LazyTranslate(...)` | Files in `tests/` | Wrap with `self.env._(...)` (Odoo 20) or `LazyTranslate(__name__)` and verify with i18n checks |
| **Community & Odoo 20** | `compat-overmocked-test` | Test file with $\ge 3$ `def test_` functions where internal `patch` + `assert_called*` count exceeds $2\times$ the test count | Small files (< 3 tests), mocks strictly on external HTTP/transport boundaries (`requests.*`, `urllib.*`, `httpx.*`, `socket.*`) | Replace internal mocks with real Odoo DB tests or keep mocks only at external transport boundaries |

Default excluded directories: `.git`, `__pycache__`, `migrations`, `i18n`, `node_modules`, `.venv`, `venv`.

> **Manual review note for Comments & Suppressions**: When inspecting churn hotspots manually, also watch for comments that merely restate the code (`# increment counter` above `counter += 1`) and stale commented-out code left behind instead of deleting it.

---

## 2. Guardrail Escalation Ladder

For every weed, aim for the highest tier that holds; if choosing a lower tier, justify it under **Why not a higher tier**:

1. **Tier 1 — Code Structure & Shared API** *(strongest)*: Make the mistake impossible via helper/base class design (e.g., an HTTP client wrapper with default `timeout`, shared secret-masking helper).
2. **Tier 2 — Deterministic Static / CI Check**: Pylint-odoo / Flake8 / AST check in CI, or an **`odoo-doctor` custom rule plugin** (`odoo-doctor rules new <slug>` using `odoo_doctor.plugin_api` v1), with 2 pass/fail fixtures and a ratchet baseline if violations exceed 15 occurrences or 25 files.
3. **Tier 3 — Pre-commit Hook / Regression Test**: `.pre-commit-config.yaml` hook or dedicated regression unit test (e.g., query-count assertion).
4. **Tier 4 — Written Rule (`AGENTS.md` / `CLAUDE.md`)** *(weakest — last resort)*: Use only for genuine judgment calls that cannot be checked mechanically.

---

## 3. Rules Registry (`.garden/rules.md`)

Whenever a guardrail is planted in `draft-pr` mode, record or update it in `.garden/rules.md` using this exact table instead of appending rules to `AGENTS.md`:

```markdown
| Rule | Enforced by | Evidence | Last verified |
|---|---|---|---|
| `orm-n-plus-one` | `scan_weeds.py` / `test_order_sync.py::test_query_count` | `replay.py` `PROVEN` at `<sha>` | `2026-12-08` |
```

- **`Rule`**: Rule ID or principle enforced by the guardrail.
- **`Enforced by`**: AST script, linter/type rule, pre-commit hook, or shared API helper enforcing it.
- **`Evidence`**: `replay.py` status (`PROVEN` at `<sha>` or `FIXTURE_VERIFIED`) and fixture paths.
- **`Last verified`**: ISO date (`YYYY-MM-DD`) when verification gates last passed.
