#!/usr/bin/env python3
"""Scan an Odoo 20 / Python repository for recurring codebase weeds and git churn hotspots.

Uses only Python 3.9+ standard library. Read-only: never modifies repository files.
"""

from __future__ import annotations

import argparse
import ast
import collections
import datetime
import fnmatch
import io
import json
import re
import shutil
import subprocess
import sys
import tokenize
from pathlib import Path
from typing import Any

DEFAULT_EXCLUDES = (
    ".git",
    "__pycache__",
    "migrations",
    "i18n",
    "node_modules",
    ".venv",
    "venv",
)

ORM_LOOP_METHODS = {"search", "search_count", "browse", "read_group", "_read_group"}
ODOO_BASE_MODELS = {
    "Model",
    "TransientModel",
    "AbstractModel",
}
MULTI_COMPANY_MODELS = {
    "sale.order",
    "account.move",
    "stock.picking",
    "stock.move",
    "purchase.order",
}
COMPANY_SCOPED_DOMAIN_FIELDS = {
    "company_id",
    "store_id",
    "shop_id",
}
COMPANY_SCOPED_DOMAIN_OPS = {"=", "in"}
HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "request"}
LOGGER_METHODS = {"debug", "info", "warning", "error", "exception", "critical"}
SECRET_TERMS = (
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "authorization",
    "partner_key",
)
EE_MODULES = {
    "sale_shopee",
    "sale_amazon",
    "account_accountant",
    "web_enterprise",
    "stock_barcode",
    "sign",
    "helpdesk",
    "planning",
    "documents",
    "studio",
    "web_studio",
    "social",
    "marketing_automation",
    "quality_control",
    "mrp_plm",
    "timesheet_grid",
    "sale_subscription",
}
TRANSLATION_WRAPPERS = {"_", "_lt", "LazyTranslate"}

CATEGORY_BY_RULE = {
    "orm-n-plus-one": "ORM & Multi-company",
    "orm-sudo-unexplained": "ORM & Multi-company",
    "orm-missing-super": "ORM & Multi-company",
    "orm-search-no-company": "ORM & Multi-company",
    "sec-http-no-timeout": "Security & Real Data",
    "sec-logger-secret": "Security & Real Data",
    "sec-bad-suppression": "Comments & Suppressions",
    "comment-unexplained-workaround": "Comments & Suppressions",
    "compat-ee-depends": "Community & Odoo 20 Compatibility",
    "compat-untranslated-error": "Community & Odoo 20 Compatibility",
    "compat-overmocked-test": "Community & Odoo 20 Compatibility",
}

BARE_NOQA_RE = re.compile(r"#\s*noqa\b(?!\s*:\s*[A-Za-z][A-Za-z0-9,\s-]*)")
NOQA_F401_RE = re.compile(r"#\s*noqa\s*:\s*F401\b")
PYLINT_BROAD_EXCEPT_RE = re.compile(
    r"#\s*pylint:\s*disable(?:-next|-line)?\s*=[^\n]*\b(?:broad-except|broad-exception-caught)\b"
)
BARE_TYPE_IGNORE_RE = re.compile(r"#\s*type:\s*ignore\b(?!\s*\[)")
WORKAROUND_COMMENT_RE = re.compile(
    r"^#\s*(?:HACK|XXX|WORKAROUND|KLUDGE|TEMP)\b\s*[:\-–—]?\s*(.*)$",
    re.IGNORECASE,
)
ISSUE_OR_URL_RE = re.compile(r"(?:#\d+|https?://|[A-Z]{2,10}-\d+)")


def is_excluded(rel_path: Path, excludes: tuple[str, ...]) -> bool:
    """Return True if any path segment or glob matches the exclusion patterns."""
    rel_posix = rel_path.as_posix()
    parts = rel_path.parts
    for pattern in excludes:
        clean = pattern.rstrip("/")
        if clean in parts:
            return True
        if fnmatch.fnmatch(rel_posix, pattern) or fnmatch.fnmatch(rel_path.name, pattern):
            return True
    return False


def _normalize_scopes(repo: Path, scopes: tuple[str, ...]) -> tuple[tuple[Path, ...], list[str]]:
    """Resolve user-provided scopes relative to repo, warning on missing or escaping paths."""
    repo_root = repo.resolve()
    normalized: list[Path] = []
    seen: set[Path] = set()
    warnings: list[str] = []
    for raw in scopes:
        if not raw:
            continue
        candidate = (repo_root / raw).resolve()
        if candidate != repo_root and not candidate.is_relative_to(repo_root):
            warnings.append(f"Scope ignored (outside repo): {raw}")
            continue
        if not candidate.exists():
            warnings.append(f"Scope not found: {raw}")
            continue
        rel = Path(".") if candidate == repo_root else candidate.relative_to(repo_root)
        if rel not in seen:
            seen.add(rel)
            normalized.append(rel)
    return tuple(normalized), warnings


def _in_scopes(rel_path: Path, scopes: tuple[Path, ...]) -> bool:
    """Return True when scopes is empty or rel_path falls inside any normalized scope."""
    if not scopes:
        return True
    for scope in scopes:
        if scope == Path(".") or rel_path == scope or rel_path.is_relative_to(scope):
            return True
    return False


def is_test_file(rel_path: Path) -> bool:
    """Return True if the file is inside a tests directory or follows test_*.py / *_test.py."""
    name = rel_path.name
    return (
        "tests" in rel_path.parts
        or "test" in rel_path.parts
        or name.startswith("test_")
        or name.endswith("_test.py")
    )


def is_ci_script(rel_path: Path) -> bool:
    """Return True if the file is a CI/maintenance script under .github/scripts."""
    return len(rel_path.parts) >= 2 and rel_path.parts[0] == ".github" and rel_path.parts[1] == "scripts"


def _attr_chain_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _attr_chain_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ""


def _is_odoo_model_class(cls_node: ast.ClassDef) -> bool:
    for base in cls_node.bases:
        chain = _attr_chain_name(base)
        if chain.split(".")[-1] in ODOO_BASE_MODELS:
            return True
    for stmt in cls_node.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id in {"_name", "_inherit"}:
                    return True
    return False


def _has_super_call(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for node in ast.walk(func_node):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "super":
            return True
    return False


def _extract_env_model_from_call(call_node: ast.Call) -> tuple[str | None, bool, bool]:
    """Extract (model_name, has_sudo, has_with_company) from env['<model>']...search()."""
    if not isinstance(call_node.func, ast.Attribute):
        return None, False, False
    target = call_node.func.value
    has_sudo = False
    has_with_company = False
    while isinstance(target, ast.Call) and isinstance(target.func, ast.Attribute):
        chain_attr = target.func.attr
        if chain_attr == "sudo":
            has_sudo = True
            target = target.func.value
        elif chain_attr == "with_company":
            has_with_company = True
            target = target.func.value
        elif chain_attr in {"with_context", "with_user"}:
            target = target.func.value
        else:
            break
    if not isinstance(target, ast.Subscript):
        return None, has_sudo, has_with_company
    env_expr = _attr_chain_name(target.value)
    if not (env_expr == "env" or env_expr.endswith(".env")):
        return None, has_sudo, has_with_company
    slc = target.slice
    if isinstance(slc, ast.Constant) and isinstance(slc.value, str):
        return slc.value, has_sudo, has_with_company
    return None, has_sudo, has_with_company


def _contains_secret_term(text: str) -> str | None:
    lowered = text.lower()
    for term in SECRET_TERMS:
        if term in lowered:
            return term
    return None


def _find_secret_in_node(node: ast.AST) -> str | None:
    """Inspect AST expressions passed to _logger.* for sensitive identifiers or keys."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            hit = _contains_secret_term(sub.id)
            if hit:
                return f"{sub.id} ({hit})"
        elif isinstance(sub, ast.Attribute):
            hit = _contains_secret_term(sub.attr)
            if hit:
                return f".{sub.attr} ({hit})"
        elif isinstance(sub, ast.Subscript):
            slc = sub.slice
            if isinstance(slc, ast.Constant) and isinstance(slc.value, str):
                hit = _contains_secret_term(slc.value)
                if hit:
                    return f"[{slc.value!r}] ({hit})"
        elif isinstance(sub, ast.JoinedStr):
            for val in sub.values:
                if isinstance(val, ast.FormattedValue):
                    hit = _find_secret_in_node(val.value)
                    if hit:
                        return hit
    return None


def _is_translation_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    if isinstance(node.func, ast.Name) and node.func.id in TRANSLATION_WRAPPERS:
        return True
    if isinstance(node.func, ast.Attribute) and node.func.attr == "_":
        return True
    return False


def _is_bare_message_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return bool(node.value.strip())
    if isinstance(node, ast.JoinedStr):
        return True
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Mod, ast.Add)):
        return _is_bare_message_expr(node.left)
    return False


def _is_company_scoped_leaf(elt: ast.AST) -> bool:
    if not isinstance(elt, (ast.Tuple, ast.List)) or len(elt.elts) < 2:
        return False
    field_node, op_node = elt.elts[0], elt.elts[1]
    if not (isinstance(field_node, ast.Constant) and isinstance(field_node.value, str)):
        return False
    if not (isinstance(op_node, ast.Constant) and isinstance(op_node.value, str)):
        return False
    field_name = field_node.value
    leaf_field = field_name.rsplit(".", 1)[-1]
    is_scoped_field = leaf_field in COMPANY_SCOPED_DOMAIN_FIELDS or any(
        leaf_field.endswith(f"_{f}") for f in COMPANY_SCOPED_DOMAIN_FIELDS
    )
    return is_scoped_field and op_node.value in COMPANY_SCOPED_DOMAIN_OPS


def _domain_has_company_scope(domain_arg: ast.List | ast.Tuple) -> bool:
    """Return True if an Odoo prefix-polish domain literal enforces company/store scope."""
    elts = domain_arg.elts

    def _parse_expr(idx: int) -> tuple[bool, int]:
        if idx >= len(elts):
            return False, idx
        cur = elts[idx]
        if isinstance(cur, ast.Constant) and isinstance(cur.value, str):
            if cur.value == "!":
                _, next_idx = _parse_expr(idx + 1)
                return False, next_idx
            if cur.value == "&":
                left, mid = _parse_expr(idx + 1)
                right, next_idx = _parse_expr(mid)
                return (left or right), next_idx
            if cur.value == "|":
                left, mid = _parse_expr(idx + 1)
                right, next_idx = _parse_expr(mid)
                return (left and right), next_idx
        return _is_company_scoped_leaf(cur), idx + 1

    idx = 0
    while idx < len(elts):
        scoped, next_idx = _parse_expr(idx)
        if scoped:
            return True
        if next_idx <= idx:
            break
        idx = next_idx
    return False


class _OdooAstVisitor(ast.NodeVisitor):
    def __init__(
        self,
        rel_posix: str,
        lines: list[str],
        is_test: bool,
        has_requests_import: bool,
        skip_orm_rules: bool = False,
    ) -> None:
        self.rel_posix = rel_posix
        self.lines = lines
        self.is_test = is_test
        self.has_requests_import = has_requests_import
        self.skip_orm_rules = skip_orm_rules
        self.loop_depth = 0
        self.dynamic_model_vars: set[str] = set()
        self.findings: list[dict[str, Any]] = []
        self._stmts: list[ast.stmt] = []
        self._funcs: list[ast.FunctionDef | ast.AsyncFunctionDef] = []

    def visit(self, node: ast.AST) -> Any:
        if not isinstance(node, ast.stmt):
            return super().visit(node)
        self._stmts.append(node)
        try:
            return super().visit(node)
        finally:
            self._stmts.pop()

    def _sudo_explained(self, call_line: int) -> bool:
        """True if '.sudo()' has a nearby reason: its line, the line above, anywhere in its
        (multi-line) statement or the line above that statement, or 'sudo' in the function header/docstring."""
        idx = call_line - 1
        lines = self.lines

        def line(i: int) -> str:
            return lines[i] if 0 <= i < len(lines) else ""

        if "#" in line(idx) or line(idx - 1).lstrip().startswith("#"):
            return True
        if self._stmts:
            start = self._stmts[-1].lineno - 1
            if any("#" in line(i) for i in range(start, idx + 1)) or line(start - 1).lstrip().startswith("#"):
                return True
        if self._funcs:
            fn = self._funcs[-1]
            head_end = fn.body[0].end_lineno or fn.body[0].lineno
            if any("sudo" in line(i).lower() for i in range(fn.lineno - 1, min(head_end, idx))):
                return True
        return False

    def _add(self, rule: str, line: int, detail: str) -> None:
        self.findings.append(
            {
                "file": self.rel_posix,
                "line": line,
                "rule": rule,
                "category": CATEGORY_BY_RULE[rule],
                "detail": detail,
            }
        )

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        saved_depth = self.loop_depth
        self.loop_depth = 0
        if not self.is_test and not self.skip_orm_rules and _is_odoo_model_class(node):
            for stmt in node.body:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name in {
                    "create",
                    "write",
                    "unlink",
                }:
                    if not _has_super_call(stmt):
                        self._add(
                            "orm-missing-super",
                            stmt.lineno,
                            f"Method '{stmt.name}' in '{node.name}' does not call super().",
                        )
        self.generic_visit(node)
        self.loop_depth = saved_depth

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        saved_depth = self.loop_depth
        saved_dyn = self.dynamic_model_vars
        self.loop_depth = 0
        self.dynamic_model_vars = set()
        self._funcs.append(node)
        self.generic_visit(node)
        self._funcs.pop()
        self.loop_depth = saved_depth
        self.dynamic_model_vars = saved_dyn

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        saved_depth = self.loop_depth
        saved_dyn = self.dynamic_model_vars
        self.loop_depth = 0
        self.dynamic_model_vars = set()
        self._funcs.append(node)
        self.generic_visit(node)
        self._funcs.pop()
        self.loop_depth = saved_depth
        self.dynamic_model_vars = saved_dyn

    def visit_Assign(self, node: ast.Assign) -> None:
        if (
            isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            and node.value.func.attr == "get"
            and _attr_chain_name(node.value.func.value).endswith("env")
            and node.value.args
        ):
            first_arg = node.value.args[0]
            is_static_model = isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str)
            if not is_static_model:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        self.dynamic_model_vars.add(target.id)
        self.generic_visit(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        saved_depth = self.loop_depth
        self.loop_depth = 0
        self.generic_visit(node)
        self.loop_depth = saved_depth

    def visit_For(self, node: ast.For) -> None:
        self.visit(node.iter)
        self.visit(node.target)
        self.loop_depth += 1
        for stmt in node.body:
            self.visit(stmt)
        self.loop_depth -= 1
        for stmt in node.orelse:
            self.visit(stmt)

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self.visit(node.iter)
        self.visit(node.target)
        self.loop_depth += 1
        for stmt in node.body:
            self.visit(stmt)
        self.loop_depth -= 1
        for stmt in node.orelse:
            self.visit(stmt)

    def visit_While(self, node: ast.While) -> None:
        self.visit(node.test)
        self.loop_depth += 1
        for stmt in node.body:
            self.visit(stmt)
        self.loop_depth -= 1
        for stmt in node.orelse:
            self.visit(stmt)

    def visit_Call(self, node: ast.Call) -> None:
        if not self.is_test:
            self._check_non_test_call(node)
        self.generic_visit(node)

    def _check_non_test_call(self, node: ast.Call) -> None:
        func = node.func
        if isinstance(func, ast.Attribute):
            attr = func.attr
            if not self.skip_orm_rules:
                # 1. N+1 ORM calls in loops (ignore re.search, UPPERCASE_REGEX.search, and polymorphic env.get(...).browse)
                if self.loop_depth > 0 and attr in ORM_LOOP_METHODS:
                    is_regex_search = (
                        attr == "search"
                        and isinstance(func.value, ast.Name)
                        and (func.value.id == "re" or func.value.id.isupper())
                    )
                    is_polymorphic_browse = (
                        attr == "browse"
                        and isinstance(func.value, ast.Name)
                        and func.value.id in self.dynamic_model_vars
                    )
                    # browse() with no ids only builds an empty recordset: no DB access
                    is_empty_browse = attr == "browse" and not node.args and not node.keywords
                    if not is_regex_search and not is_polymorphic_browse and not is_empty_browse:
                        self._add(
                            "orm-n-plus-one",
                            node.lineno,
                            f"ORM '.{attr}()' called inside a loop.",
                        )

                # 2. Unexplained .sudo()
                if attr == "sudo":
                    if not self._sudo_explained(node.lineno):
                        self._add(
                            "orm-sudo-unexplained",
                            node.lineno,
                            "'.sudo()' call without an explanation comment (same/preceding line, same statement, or 'sudo' in function header).",
                        )

                # 3. .sudo().search / search_count on multi-company models without company_id or with_company()
                if attr in {"search", "search_count"}:
                    model_name, has_sudo, has_with_company = _extract_env_model_from_call(node)
                    if model_name in MULTI_COMPANY_MODELS and has_sudo and not has_with_company:
                        domain_arg = node.args[0] if node.args else None
                        if domain_arg is None:
                            for kw in node.keywords:
                                if kw.arg == "domain":
                                    domain_arg = kw.value
                                    break
                        if isinstance(domain_arg, (ast.List, ast.Tuple)):
                            if not _domain_has_company_scope(domain_arg):
                                self._add(
                                    "orm-search-no-company",
                                    node.lineno,
                                    f"'{model_name}.sudo().{attr}()' domain literal does not filter by company_id or store scope.",
                                )

            # 4. HTTP call without timeout (avoid dict.get false positives on variables named session)
            if attr in HTTP_METHODS:
                is_requests_mod = isinstance(func.value, ast.Name) and func.value.id == "requests"
                is_http_session = self.has_requests_import and (
                    (isinstance(func.value, ast.Name) and func.value.id.endswith("session"))
                    or (isinstance(func.value, ast.Attribute) and func.value.attr.endswith("session"))
                )
                is_dict_get = (
                    is_http_session
                    and attr == "get"
                    and len(node.args) >= 2
                    and not any(kw.arg in {"params", "headers", "timeout"} for kw in node.keywords)
                )
                if is_requests_mod or (is_http_session and not is_dict_get):
                    kw_names = {kw.arg for kw in node.keywords if kw.arg}
                    if "timeout" not in kw_names:
                        self._add(
                            "sec-http-no-timeout",
                            node.lineno,
                            f"HTTP '{_attr_chain_name(func)}()' missing explicit timeout= argument.",
                        )

            # 5. Logger potentially leaking secret/token
            if attr in LOGGER_METHODS and isinstance(func.value, ast.Name) and func.value.id == "_logger":
                args_to_check: list[ast.AST] = []
                if node.args:
                    first = node.args[0]
                    if isinstance(first, ast.JoinedStr):
                        args_to_check.append(first)
                    elif not isinstance(first, ast.Constant):
                        args_to_check.append(first)
                    args_to_check.extend(node.args[1:])
                for kw in node.keywords:
                    args_to_check.append(kw.value)
                for arg in args_to_check:
                    hit = _find_secret_in_node(arg)
                    if hit:
                        self._add(
                            "sec-logger-secret",
                            node.lineno,
                            f"Logger call references sensitive expression '{hit}'.",
                        )
                        break

        # 6. Untranslated UserError / ValidationError
        err_name = ""
        if isinstance(func, ast.Name):
            err_name = func.id
        elif isinstance(func, ast.Attribute):
            err_name = func.attr
        if err_name in {"UserError", "ValidationError"} and node.args:
            first_arg = node.args[0]
            if not _is_translation_call(first_arg) and _is_bare_message_expr(first_arg):
                self._add(
                    "compat-untranslated-error",
                    node.lineno,
                    f"{err_name}() message is not wrapped in self.env._() or LazyTranslate().",
                )


def scan_suppressions(rel_path: Path, lines: list[str]) -> list[dict[str, Any]]:
    """Detect dangerous or blanket lint/type suppressions."""
    findings: list[dict[str, Any]] = []
    rel_posix = rel_path.as_posix()
    is_init = rel_path.name == "__init__.py"

    for lineno, line in enumerate(lines, start=1):
        if "#" not in line:
            continue
        if is_init and NOQA_F401_RE.search(line):
            continue
        if BARE_NOQA_RE.search(line):
            findings.append(
                {
                    "file": rel_posix,
                    "line": lineno,
                    "rule": "sec-bad-suppression",
                    "category": CATEGORY_BY_RULE["sec-bad-suppression"],
                    "detail": "Bare '# noqa' without an explicit error code.",
                }
            )
        if PYLINT_BROAD_EXCEPT_RE.search(line):
            findings.append(
                {
                    "file": rel_posix,
                    "line": lineno,
                    "rule": "sec-bad-suppression",
                    "category": CATEGORY_BY_RULE["sec-bad-suppression"],
                    "detail": "Suppression disables broad-except / broad-exception-caught.",
                }
            )
        if BARE_TYPE_IGNORE_RE.search(line):
            findings.append(
                {
                    "file": rel_posix,
                    "line": lineno,
                    "rule": "sec-bad-suppression",
                    "category": CATEGORY_BY_RULE["sec-bad-suppression"],
                    "detail": "Bare '# type: ignore' without specific error code '[...]'.",
                }
            )
    return findings


def scan_unexplained_workarounds(rel_path: Path, source: str) -> list[dict[str, Any]]:
    """Flag HACK/XXX/WORKAROUND/KLUDGE/TEMP comments without explanation or issue ref."""
    if is_test_file(rel_path):
        return []
    findings: list[dict[str, Any]] = []
    rel_posix = rel_path.as_posix()
    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        for tok in tokens:
            if tok.type != tokenize.COMMENT:
                continue
            m = WORKAROUND_COMMENT_RE.match(tok.string.strip())
            if not m:
                continue
            rest = m.group(1).strip()
            words = [w for w in re.findall(r"[A-Za-z0-9_]+", rest) if len(w) >= 2]
            if ISSUE_OR_URL_RE.search(rest) or len(words) >= 3:
                continue
            findings.append(
                {
                    "file": rel_posix,
                    "line": tok.start[0],
                    "rule": "comment-unexplained-workaround",
                    "category": CATEGORY_BY_RULE["comment-unexplained-workaround"],
                    "detail": "Workaround/HACK comment lacks explanation or issue reference.",
                }
            )
    except (tokenize.TokenError, IndentationError):
        return findings
    return findings


def scan_manifest(rel_path: Path, source: str) -> list[dict[str, Any]]:
    """Check __manifest__.py for Enterprise module dependencies."""
    findings: list[dict[str, Any]] = []
    try:
        data = ast.literal_eval(source)
    except (SyntaxError, ValueError):
        return findings
    if not isinstance(data, dict):
        return findings
    depends = data.get("depends") or []
    if isinstance(depends, (list, tuple)):
        ee_hits = [dep for dep in depends if isinstance(dep, str) and dep in EE_MODULES]
        if ee_hits:
            findings.append(
                {
                    "file": rel_path.as_posix(),
                    "line": 1,
                    "rule": "compat-ee-depends",
                    "category": CATEGORY_BY_RULE["compat-ee-depends"],
                    "detail": f"Manifest depends on Enterprise module(s): {', '.join(ee_hits)}.",
                }
            )
    return findings


TRANSPORT_PATCH_PREFIXES = ("requests.", "urllib.", "httpx.", "aiohttp.", "socket.", "time.sleep")


def _is_transport_patch(call_node: ast.Call) -> bool:
    """Return True if patch() targets an external HTTP/network transport boundary."""
    if not call_node.args:
        return False
    first = call_node.args[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        target = first.value
        return any(target.startswith(p) or f".{p}" in target for p in TRANSPORT_PATCH_PREFIXES)
    return False


def scan_overmocked_test(rel_path: Path, tree: ast.AST, source: str) -> list[dict[str, Any]]:
    """Flag test files where internal mock patches and call assertions overwhelm real tests."""
    test_count = 0
    mock_count = 0
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            test_count += 1
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                if node.func.attr == "patch":
                    if not _is_transport_patch(node):
                        mock_count += 1
                elif node.func.attr.startswith("assert_called"):
                    mock_count += 1
            elif isinstance(node.func, ast.Name) and node.func.id == "patch":
                if not _is_transport_patch(node):
                    mock_count += 1
    if test_count >= 3 and mock_count > 2 * test_count:
        return [
            {
                "file": rel_path.as_posix(),
                "line": 1,
                "rule": "compat-overmocked-test",
                "category": CATEGORY_BY_RULE["compat-overmocked-test"],
                "detail": (
                    f"Over-mocked test file: {mock_count} mock/assert_called calls "
                    f"across {test_count} test methods."
                ),
            }
        ]
    return []


def compute_churn_hotspots(
    repo: Path,
    commits: int,
    churn_threshold: int,
    excludes: tuple[str, ...],
    scopes: tuple[Path, ...] = (),
) -> tuple[int, list[dict[str, Any]], list[str]]:
    """Return (commits_scanned, hotspots, warnings) from recent git history."""
    warnings: list[str] = []
    if commits <= 0:
        return 0, [], warnings

    git_cmd = ["git", "log", f"-n{commits}", "--name-only", "--pretty=format:__COMMIT__%H"]
    if scopes and Path(".") not in scopes:
        git_cmd.extend(["--", *[s.as_posix() for s in scopes]])

    proc = subprocess.run(
        git_cmd,
        cwd=repo,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        err = proc.stderr.strip() or "git log failed"
        warnings.append(f"Churn skipped: {err}")
        return 0, [], warnings

    counts: collections.Counter[str] = collections.Counter()
    commit_count = 0
    current_files: set[str] = set()
    for raw in proc.stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("__COMMIT__"):
            for f in current_files:
                counts[f] += 1
            current_files = set()
            commit_count += 1
            continue
        rel = Path(line)
        if rel.name == "__manifest__.py" or is_excluded(rel, excludes) or not _in_scopes(rel, scopes):
            continue
        current_files.add(line)

    for f in current_files:
        counts[f] += 1

    hotspots = [
        {"file": path, "touches": cnt}
        for path, cnt in counts.most_common()
        if cnt >= churn_threshold
    ]
    return commit_count, hotspots, warnings


def _extract_score_summary(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, (int, float)):
        return {"overall": raw}
    if isinstance(raw, dict):
        overall = raw.get("overall")
        if overall is None:
            overall = raw.get("score")
        out: dict[str, Any] = {}
        if overall is not None:
            out["overall"] = overall
        if raw.get("label"):
            out["label"] = raw["label"]
        return out or None
    return None


def _rel_doctor_path(file_path: Any, repo_prefix: str) -> Any:
    if isinstance(file_path, str) and repo_prefix and file_path.startswith(repo_prefix):
        return file_path[len(repo_prefix):].lstrip("/")
    return file_path


def run_odoo_doctor(repo: Path) -> tuple[dict[str, Any] | None, list[str]]:
    """Optionally run `odoo-doctor scan --json` and return compact scores & fix_priorities."""
    exe = shutil.which("odoo-doctor")
    if not exe:
        return None, ["odoo-doctor not found on PATH; skipped --odoo-doctor enrichment."]
    try:
        proc = subprocess.run(
            [exe, "scan", str(repo), "--json"],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, [f"odoo-doctor scan failed: {exc}"]

    if not proc.stdout.strip():
        err = proc.stderr.strip() or f"exit {proc.returncode}"
        return None, [f"odoo-doctor scan returned empty output ({err})."]
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return None, [f"odoo-doctor scan failed (exit {proc.returncode}): invalid JSON ({exc})."]
    if not isinstance(data, dict):
        return None, ["odoo-doctor scan returned unexpected JSON root."]

    proj = (
        _extract_score_summary(data.get("project_score"))
        or _extract_score_summary(data.get("overall_score"))
        or _extract_score_summary(data.get("score"))
    )
    overall_score = proj.get("overall") if proj else None
    overall_label = proj.get("label") if proj else None

    repo_prefix = str(repo.resolve()).rstrip("/") + "/"
    modules_summary: dict[str, Any] = {}
    raw_priorities: list[dict[str, Any]] = []
    raw_modules = data.get("modules")
    if isinstance(raw_modules, dict):
        for mod_name, mod_data in raw_modules.items():
            if not isinstance(mod_data, dict):
                continue
            modules_summary[str(mod_name)] = _extract_score_summary(mod_data.get("score"))
            fps = mod_data.get("fix_priorities")
            if isinstance(fps, list):
                for item in fps:
                    if not isinstance(item, dict):
                        continue
                    raw_priorities.append(
                        {
                            "module": str(mod_name),
                            "rule": item.get("rule"),
                            "file_path": _rel_doctor_path(item.get("file_path"), repo_prefix),
                            "line": item.get("line"),
                            "roi": item.get("roi"),
                            "score_gain": item.get("score_gain"),
                            "fixable": item.get("fixable"),
                        }
                    )

    def _priority_key(entry: dict[str, Any]) -> tuple[float, float]:
        roi = entry.get("roi")
        gain = entry.get("score_gain")
        roi_val = float(roi) if isinstance(roi, (int, float)) else 0.0
        gain_val = float(gain) if isinstance(gain, (int, float)) else 0.0
        return (roi_val, gain_val)

    raw_priorities.sort(key=_priority_key, reverse=True)
    return (
        {
            "overall_score": overall_score,
            "overall_label": overall_label,
            "modules": modules_summary,
            "top_fix_priorities": raw_priorities[:5],
        },
        [],
    )


def scan_repository(
    repo: Path,
    commits: int = 20,
    churn_threshold: int = 3,
    excludes: tuple[str, ...] = DEFAULT_EXCLUDES,
    include_odoo_doctor: bool = False,
    scopes: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Scan all Python files in repo and collect findings + churn hotspots."""
    findings: list[dict[str, Any]] = []
    warnings: list[str] = []
    files_scanned = 0
    scope_requested = bool(scopes)
    norm_scopes, scope_warnings = _normalize_scopes(repo, scopes)
    warnings.extend(scope_warnings)

    if scope_requested and not norm_scopes:
        commits_scanned, hotspots, churn_warnings = 0, [], []
    else:
        for py_file in sorted(repo.rglob("*.py")):
            rel = py_file.relative_to(repo)
            if is_excluded(rel, excludes) or not _in_scopes(rel, norm_scopes):
                continue
            files_scanned += 1
            try:
                source = py_file.read_text(encoding="utf-8")
            except UnicodeDecodeError as exc:
                warnings.append(f"{rel.as_posix()}: skipped (decode error: {exc})")
                continue

            lines = source.splitlines()
            findings.extend(scan_suppressions(rel, lines))
            findings.extend(scan_unexplained_workarounds(rel, source))

            if rel.name == "__manifest__.py":
                findings.extend(scan_manifest(rel, source))
                continue

            try:
                tree = ast.parse(source, filename=rel.as_posix())
            except SyntaxError as exc:
                warnings.append(f"{rel.as_posix()}: skipped AST scan (SyntaxError line {exc.lineno})")
                continue

            has_requests_import = any(
                (isinstance(n, ast.Import) and any(alias.name == "requests" for alias in n.names))
                or (isinstance(n, ast.ImportFrom) and n.module == "requests")
                for n in ast.walk(tree)
            )
            test_flag = is_test_file(rel)
            ci_script_flag = is_ci_script(rel)
            visitor = _OdooAstVisitor(
                rel.as_posix(),
                lines,
                test_flag,
                has_requests_import,
                skip_orm_rules=ci_script_flag,
            )
            visitor.visit(tree)
            findings.extend(visitor.findings)

            if test_flag:
                findings.extend(scan_overmocked_test(rel, tree, source))

        commits_scanned, hotspots, churn_warnings = compute_churn_hotspots(
            repo, commits, churn_threshold, excludes, scopes=norm_scopes
        )
    warnings.extend(churn_warnings)

    doctor_summary: dict[str, Any] | None = None
    if include_odoo_doctor and (not scope_requested or norm_scopes):
        doctor_summary, doctor_warnings = run_odoo_doctor(repo)
        warnings.extend(doctor_warnings)
        if doctor_summary and norm_scopes and Path(".") not in norm_scopes:
            doctor_summary["top_fix_priorities"] = [
                item
                for item in doctor_summary.get("top_fix_priorities", [])
                if isinstance(item.get("file_path"), str)
                and item["file_path"]
                and _in_scopes(Path(item["file_path"]), norm_scopes)
            ]
            scoped_roots = {s.parts[0] for s in norm_scopes if s.parts}
            if scoped_roots:
                doctor_summary["modules"] = {
                    name: info
                    for name, info in doctor_summary.get("modules", {}).items()
                    if name in scoped_roots
                }

    by_category: dict[str, int] = collections.Counter(f["category"] for f in findings)
    by_rule: dict[str, int] = collections.Counter(f["rule"] for f in findings)
    affected_files = sorted({f["file"] for f in findings})

    report: dict[str, Any] = {
        "repo": str(repo.resolve()),
        "files_scanned": files_scanned,
        "commits_scanned": commits_scanned,
        "churn_threshold": churn_threshold,
        "churn_hotspots": hotspots,
        "findings": findings,
        "summary": {
            "total_findings": len(findings),
            "affected_files": len(affected_files),
            "by_category": dict(by_category),
            "by_rule": dict(by_rule),
        },
        "warnings": warnings,
    }
    if scope_requested:
        report["scopes"] = [s.as_posix() for s in norm_scopes]
    if doctor_summary is not None:
        report["odoo_doctor"] = doctor_summary
    return report


def update_watchlist(path: Path, report: dict[str, Any], today: str | None = None) -> list[tuple[str, int, str, str]]:
    """Update `rule<TAB>count<TAB>last_seen<TAB>note` where count = number of distinct runs (days)
    in which the rule appeared. Re-running on the same day does not double count."""
    today = today or datetime.date.today().isoformat()
    rows: dict[str, tuple[int, str, str]] = {}
    if path.is_file():
        for raw in path.read_text(encoding="utf-8").splitlines():
            parts = raw.split("\t")
            if len(parts) >= 3 and parts[1].isdigit():
                rows[parts[0]] = (int(parts[1]), parts[2], parts[3] if len(parts) > 3 else "")
    for rule, n in report["summary"]["by_rule"].items():
        count, last_seen, _ = rows.get(rule, (0, "", ""))
        rows[rule] = (count if last_seen == today else count + 1, today, f"findings={n}")
    path.parent.mkdir(parents=True, exist_ok=True)
    out = [(r, c, d, note) for r, (c, d, note) in sorted(rows.items())]
    path.write_text("".join(f"{r}\t{c}\t{d}\t{note}\n" for r, c, d, note in out), encoding="utf-8")
    return out


def format_human(report: dict[str, Any]) -> str:
    """Format scan results as a concise human-readable report."""
    lines = [
        f"Repo: {report['repo']}",
    ]
    if report.get("scopes"):
        lines.append(f"Scope: {', '.join(report['scopes'])}")
    lines.extend(
        [
            f"Python files scanned: {report['files_scanned']} | Commits scanned: {report['commits_scanned']}",
            f"Total findings: {report['summary']['total_findings']} across {report['summary']['affected_files']} files",
            "",
        ]
    )

    hotspots = report["churn_hotspots"]
    lines.append(f"Churn hotspots (touched >= {report['churn_threshold']} in last {report['commits_scanned']} commits): {len(hotspots)}")
    for item in hotspots[:10]:
        lines.append(f"  - {item['file']} ({item['touches']} commits)")
    lines.append("")

    by_cat: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for finding in report["findings"]:
        by_cat[finding["category"]].append(finding)

    for cat in (
        "ORM & Multi-company",
        "Security & Real Data",
        "Community & Odoo 20 Compatibility",
        "Comments & Suppressions",
    ):
        cat_findings = by_cat.get(cat, [])
        lines.append(f"[{cat}] ({len(cat_findings)} findings)")
        if not cat_findings:
            lines.append("  (none)")
            lines.append("")
            continue
        rule_counts = collections.Counter(f["rule"] for f in cat_findings)
        for rule, cnt in rule_counts.most_common():
            samples = [f for f in cat_findings if f["rule"] == rule][:3]
            sample_str = ", ".join(f"{s['file']}:{s['line']}" for s in samples)
            lines.append(f"  - {rule}: {cnt} (e.g. {sample_str})")
        lines.append("")

    doctor = report.get("odoo_doctor")
    if isinstance(doctor, dict):
        lines.append("[Odoo Doctor]")
        if doctor.get("overall_score") is not None:
            label = f" ({doctor['overall_label']})" if doctor.get("overall_label") else ""
            lines.append(f"  - overall_score: {doctor['overall_score']}{label}")
        modules = doctor.get("modules") or {}
        if modules:
            mod_parts = []
            for name, info in sorted(modules.items()):
                if isinstance(info, dict) and info.get("overall") is not None:
                    lbl = f" ({info['label']})" if info.get("label") else ""
                    mod_parts.append(f"{name}: {info['overall']}{lbl}")
                elif info is not None:
                    mod_parts.append(f"{name}: {info}")
            if mod_parts:
                lines.append(f"  - modules: {', '.join(mod_parts)}")
        priorities = doctor.get("top_fix_priorities") or []
        if priorities:
            lines.append("  - top_fix_priorities:")
            for item in priorities:
                lines.append(
                    f"    * [{item.get('module')}] {item.get('rule')} at "
                    f"{item.get('file_path')}:{item.get('line')} "
                    f"(roi={item.get('roi')}, gain={item.get('score_gain')})"
                )
        lines.append("")

    if report["warnings"]:
        lines.append("Warnings:")
        for w in report["warnings"]:
            lines.append(f"  ! {w}")

    return "\n".join(lines).rstrip()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Scan an Odoo 20 / Python repo for recurring weeds and churn hotspots."
    )
    parser.add_argument("--repo", default=".", help="Path to repository root (default: .)")
    parser.add_argument("--commits", type=int, default=20, help="Recent commits for churn analysis (default: 20)")
    parser.add_argument("--churn-threshold", type=int, default=3, help="Min touches to flag hotspot (default: 3)")
    parser.add_argument("--exclude", action="append", default=[], help="Additional glob/dir to exclude (repeatable)")
    parser.add_argument(
        "--scope",
        action="append",
        default=[],
        help="Limit scan and churn analysis to repo-relative subdir/file (repeatable)",
    )
    parser.add_argument("--json", action="store_true", help="Output JSON")
    parser.add_argument(
        "--odoo-doctor",
        action="store_true",
        help="Optionally run `odoo-doctor scan --json` if installed and merge health scores & fix_priorities into the report.",
    )
    parser.add_argument(
        "--watchlist",
        help="TSV file to record recurring rules across runs (dry-run: use a path OUTSIDE the repo, "
        "e.g. ~/.agents/state/odoo-gardener/<repo>.tsv)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        print(f"Error: repository directory not found: {repo}", file=sys.stderr)
        return 2

    excludes = DEFAULT_EXCLUDES + tuple(args.exclude)
    report = scan_repository(
        repo=repo,
        commits=args.commits,
        churn_threshold=args.churn_threshold,
        excludes=excludes,
        include_odoo_doctor=args.odoo_doctor,
        scopes=tuple(args.scope),
    )
    if args.watchlist:
        update_watchlist(Path(args.watchlist).expanduser(), report)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(format_human(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
