#!/usr/bin/env python3
"""Fail on test-writing patterns that let a green suite prove nothing.

Ported from rjmendez/bma360dx-firmware scripts/check_test_honesty.py. A 2026-09 adversarial
audit of that suite mutated the code
under ~330 suspect tests and found 180 that stayed green with the behaviour they
name removed. Most of the damage came from a handful of shapes that are visible
in the syntax tree, so this script rejects them mechanically:

  or-true            ``assert x or True`` -- the assertion cannot fail.
  assert-true        ``assert True`` / ``assertTrue(True)`` -- ditto.
  broad-raises       ``pytest.raises(Exception)`` or another broad built-in class
                     (ValueError, TypeError, KeyError, RuntimeError, OSError, ...;
                     see BROAD_EXC) without a real ``match=`` (and unittest
                     ``assertRaises`` / an empty ``assertRaisesRegex`` pattern). A
                     match that matches anything (``""``, ``".*"``) does not count.
                     Any unrelated error on the way in satisfies it.
  swallowed-assert   an assert inside ``try`` whose handler catches AssertionError
                     (or Exception / bare except) and does not re-raise.
  no-assertions      a test function that asserts nothing, directly or through a
                     helper (same file, a sibling test-helper module, or a name in
                     the allowlist's ``[helpers]``).
  xfail-not-strict   ``xfail`` without ``strict=True``; an unexpected pass must fail.
  source-grep        (warn) a test that reads a non-test source file (.c .h .v .py ...) and asserts a
                     substring or regex of its text: it pins the spelling of the unit under test, not its
                     behaviour (AGENTS rule 2). A test that also writes or copies files (a mutation
                     test that edits the source and runs it) is not flagged.
  no-twin            (warn) a test whose ``pytest.raises`` / ``assertRaises`` block calls a function that
                     no other test of the module (and no other statement of the same test) calls and
                     asserts on: a negative test without its positive twin (AGENTS rule 3).
  env-skipif         a skip condition that reads an environment variable which is
                     not a documented live-smoke opt-in. Such a test never runs in
                     CI, and an always-skipped test is no test.
  module-skip        (warn, ratcheted) a module-level skip: ``pytestmark`` skip/skipif or
                     ``pytest.skip(..., allow_module_level=True)``; the whole file goes dark.
  skip-no-reason     (warn, ratcheted) a skip/skipif/pytest.skip without a reason string.

Justified exceptions live in scripts/test_honesty_allowlist.toml, one entry per
(file, test, rule) with a reason, an `added` date and an `owner`; an entry added on or after
2026-12-01 also needs an `expires` date, and an expired entry fails. Entries are keyed by name, not line number, so
unrelated edits do not churn them. The initial list is the pre-existing debt at
3a1ad78; it is meant to shrink. An entry that no longer matches anything is
reported as stale (a failure with --fail-stale).

Usage:
    python3 scripts/check_test_honesty.py                 # check, exit 1 on violations
    python3 scripts/check_test_honesty.py --fail-stale    # also fail on stale entries
    python3 scripts/check_test_honesty.py --write-allowlist  # regenerate (keeps reasons)
    python3 scripts/check_test_honesty.py --shrink-from base.toml  # also fail if the allowlist grew
    python3 scripts/check_test_honesty.py path/to/test_x.py  # check selected files

Zero dependencies beyond the standard library (tomllib needs Python 3.11+).
"""
from __future__ import annotations

import argparse
import ast
import datetime
import os
import pathlib
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field

REPO = pathlib.Path(__file__).resolve().parent.parent
ALLOWLIST = REPO / "scripts" / "test_honesty_allowlist.toml"
AGENTS_DOC = REPO / "docs" / "test-writing-rules.md"

RULES = (
    "or-true",
    "assert-true",
    "broad-raises",
    "swallowed-assert",
    "no-assertions",
    "xfail-not-strict",
    "env-skipif",
    "weak-assert",
    "always-skip",
    "raising-stub",
    "sleep",
    "module-skip",
    "skip-no-reason",
    "source-grep",
    "no-twin",
)
# Warn-level rules: reported, never allowlisted per test; the count per rule may not
# exceed its ceiling in the allowlist's [warn_baseline] table (a ratchet that only shrinks).
WARN_RULES = ("weak-assert", "always-skip", "raising-stub", "sleep", "module-skip", "skip-no-reason",
              "source-grep", "no-twin")

# Exception classes so broad that, without match=, "it raised" says nothing about why.
BROAD_EXC = {"Exception", "BaseException", "ValueError", "TypeError", "KeyError",
             "RuntimeError", "OSError", "IOError", "EnvironmentError", "AttributeError",
             "LookupError", "IndexError", "ArithmeticError", "AssertionError"}
# match= / assertRaisesRegex patterns that match any message, so they pin nothing.
TRIVIAL_PATTERNS = {"", ".", ".*", ".+", "(?s).*", "(?s).+", "^", "$", "^.*$", "\\w", "\\S"}
# Handlers that catch a failed assert.
SWALLOWING_EXC = {"AssertionError", "Exception", "BaseException"}
# Calls that are assertions in their own right (besides assert* / *.assert_*).
ASSERTING_CALLS = {"raises", "warns", "deprecated_call", "fail", "approx_equal"}
# Calls that hand a caught exception on to be asserted later.
RECORDING_CALLS = {"append", "put", "put_nowait", "add", "set_exception", "extend"}
EXCLUDED_PARTS = {".git", "node_modules", ".venv", "venv", "__pycache__", "fixtures",
                  "site-packages", ".mypy_cache", ".pytest_cache"}


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    rule: str
    test: str
    message: str

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.path, self.test, self.rule)


@dataclass
class Config:
    opt_ins: dict[str, str] = field(default_factory=dict)
    helpers: set[str] = field(default_factory=set)
    allow: dict[tuple[str, str, str], str] = field(default_factory=dict)
    warn_baseline: dict[str, int] = field(default_factory=dict)
    meta: dict[tuple[str, str, str], dict[str, str]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


# Every entry carries `added` (ISO date) and `owner`; an entry added on or after this date also needs `expires`
# (the day the debt must be fixed or the entry renewed in review). Older entries predate the field.
EXPIRES_REQUIRED_FROM = datetime.date(2026, 12, 1)
META_FIELDS = ("added", "owner", "expires")


# --------------------------------------------------------------------------- utils

def _dotted(node: ast.AST) -> str:
    """'pytest.mark.skipif' for the matching Attribute chain, '' if not a plain chain."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return ""


def _call_name(call: ast.Call) -> str:
    """Last component of the callee: 'raises' for pytest.raises(...)."""
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _exc_names(node: ast.AST | None) -> set[str]:
    if node is None:
        return set()
    if isinstance(node, ast.Tuple):
        out: set[str] = set()
        for elt in node.elts:
            out |= _exc_names(elt)
        return out
    name = _dotted(node)
    return {name.rsplit(".", 1)[-1]} if name else set()


def _real_pattern(node: ast.AST | None) -> bool:
    """False for a missing pattern or a literal one that matches any message."""
    if node is None:
        return False
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str) and node.value.strip() not in TRIVIAL_PATTERNS
    return True  # a computed pattern: give it the benefit of the doubt


def _truthy_constant(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and bool(node.value) and node.value is not Ellipsis


def _walk_no_defs(node: ast.AST):
    """ast.walk that does not descend into nested function/class/lambda bodies."""
    stack = list(ast.iter_child_nodes(node))
    while stack:
        cur = stack.pop()
        yield cur
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        stack.extend(ast.iter_child_nodes(cur))


def _is_assert_call(call: ast.Call) -> bool:
    name = _call_name(call)
    return name.startswith("assert") or name.startswith("_assert") or name in ASSERTING_CALLS


# ------------------------------------------------------------------ env tracking

def _env_keys_direct(expr: ast.AST) -> set[str]:
    """Environment variable names read by ``expr`` itself ('<dynamic>' if not literal)."""
    found: set[str] = set()

    def key_of(arg: ast.AST | None) -> str:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            return arg.value
        return "<dynamic>"

    for node in ast.walk(expr):
        if isinstance(node, ast.Call):
            name = _dotted(node.func)
            if name in {"os.environ.get", "environ.get", "os.getenv", "getenv",
                        "os.environ.__contains__"}:
                found.add(key_of(node.args[0] if node.args else None))
        elif isinstance(node, ast.Subscript) and _dotted(node.value) in {"os.environ", "environ"}:
            found.add(key_of(node.slice))
        elif isinstance(node, ast.Compare) and any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops):
            if any(_dotted(c) in {"os.environ", "environ"} for c in node.comparators):
                found.add(key_of(node.left))
    return found


class _EnvIndex:
    """Module-level names and functions -> the env vars they (transitively) read."""

    def __init__(self, tree: ast.Module):
        self.names: dict[str, set[str]] = {}
        self.funcs: dict[str, ast.AST] = {}
        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.funcs[stmt.name] = stmt
        for stmt in tree.body:
            targets: list[ast.expr] = []
            value = None
            if isinstance(stmt, ast.Assign):
                targets, value = stmt.targets, stmt.value
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                targets, value = [stmt.target], stmt.value
            if value is None:
                continue
            keys = self.resolve(value)
            for tgt in targets:
                if isinstance(tgt, ast.Name):
                    self.names[tgt.id] = keys

    def resolve(self, expr: ast.AST, _seen: frozenset[str] = frozenset()) -> set[str]:
        keys = _env_keys_direct(expr)
        for node in ast.walk(expr):
            if isinstance(node, ast.Name):
                keys |= self.names.get(node.id, set())
                fn = self.funcs.get(node.id)
                if fn is not None and node.id not in _seen:
                    keys |= self.resolve(fn, _seen | {node.id})
        return keys


# --------------------------------------------------------------- per-file check

class _HelperIndex:
    """Which functions (in this file and sibling helper modules) contain assertions."""

    def __init__(self, tree: ast.Module, path: pathlib.Path, extra: set[str]):
        self.defs: dict[str, list[ast.AST]] = {}
        self._collect(tree)
        for mod_path in self._sibling_modules(tree, path):
            try:
                self._collect(ast.parse(mod_path.read_text(encoding="utf-8")))
            except (OSError, SyntaxError, UnicodeDecodeError):
                continue
        self.extra = extra
        self._memo: dict[str, bool] = {}

    def _collect(self, tree: ast.Module) -> None:
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.defs.setdefault(node.name, []).append(node)

    @staticmethod
    def _sibling_modules(tree: ast.Module, path: pathlib.Path) -> list[pathlib.Path]:
        """Modules imported from the test's own directory (helpers.py, _support.py...)."""
        here = path.parent
        out = []
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.ImportFrom) and node.module:
                if node.level <= 1:
                    names.append(node.module)
            elif isinstance(node, ast.ImportFrom) and node.level == 1:
                names.extend(a.name for a in node.names)
            elif isinstance(node, ast.Import):
                names.extend(a.name for a in node.names)
            for name in names:
                cand = here.joinpath(*name.split(".")).with_suffix(".py")
                if cand.is_file() and cand != path:
                    out.append(cand)
        return out

    def asserts(self, fn: ast.AST) -> bool:
        return self._asserts(fn, frozenset())

    def _asserts(self, fn: ast.AST, seen: frozenset[str]) -> bool:
        for node in ast.walk(fn):
            if isinstance(node, ast.Assert):
                return True
            if isinstance(node, ast.Raise) and "AssertionError" in _exc_names(
                    node.exc.func if isinstance(node.exc, ast.Call) else node.exc):
                return True
            if isinstance(node, ast.Call):
                if _is_assert_call(node):
                    return True
                name = _call_name(node)
                if name in self.extra:
                    return True
                if name and name not in seen and self._helper_asserts(name, seen):
                    return True
        return False

    def _helper_asserts(self, name: str, seen: frozenset[str]) -> bool:
        if name in self._memo:
            return self._memo[name]
        self._memo[name] = False  # cycle guard
        result = any(self._asserts(d, seen | {name}) for d in self.defs.get(name, ()))
        self._memo[name] = result
        return result


class _Checker(ast.NodeVisitor):
    def __init__(self, rel: str, path: pathlib.Path, tree: ast.Module, cfg: Config,
                 is_test_module: bool):
        self.rel = rel
        self.cfg = cfg
        self.is_test_module = is_test_module
        self.scope: list[str] = []
        self.out: list[Violation] = []
        self.env = _EnvIndex(tree)
        self.helpers = _HelperIndex(tree, path, cfg.helpers)
        self.parents = {child: parent for parent in ast.walk(tree)
                        for child in ast.iter_child_nodes(parent)}

    # scope bookkeeping -------------------------------------------------------
    def _qual(self) -> str:
        return "::".join(self.scope) if self.scope else "<module>"

    def _add(self, node: ast.AST, rule: str, message: str) -> None:
        self.out.append(Violation(self.rel, getattr(node, "lineno", 0), rule, self._qual(), message))

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.scope.append(node.name)
        for dec in node.decorator_list:
            self.visit(dec)
        for stmt in node.body:
            self.visit(stmt)
        self.scope.pop()

    def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scope.append(node.name)
        for dec in node.decorator_list:
            self.visit(dec)
        if self.is_test_module and node.name.startswith("test") and len(self.scope) <= 2 \
                and not self.helpers.asserts(node):
            self._add(node, "no-assertions",
                      "test asserts nothing (no assert, assert* call, pytest.raises, or "
                      "asserting helper)")
        if self.is_test_module and node.name.startswith("test") and len(self.scope) <= 2:
            self._check_test_body(node)
        elif self.is_test_module and any(
                isinstance(s, ast.Raise) and s.exc is not None and _dotted(
                    s.exc.func if isinstance(s.exc, ast.Call) else s.exc) == "AssertionError"
                for s in node.body):
            self._add(node, "raising-stub", "helper/stub raises AssertionError: code under test with "
                      "`except Exception` swallows it; record calls and assert the list instead")
        for stmt in node.body:
            self.visit(stmt)
        self.scope.pop()

    def _check_test_body(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for s in node.body:
            if isinstance(s, ast.Expr) and isinstance(s.value, ast.Call) \
                    and _dotted(s.value.func) in {"pytest.skip", "self.skipTest"}:
                self._add(s, "always-skip", "test body skips unconditionally")
        asserts = [n for s in node.body for n in [s, *_walk_no_defs(s)] if isinstance(n, ast.Assert)]
        if asserts and all(
                isinstance(a.test, ast.Compare) and len(a.test.ops) == 1
                and isinstance(a.test.ops[0], ast.IsNot) and isinstance(a.test.comparators[0], ast.Constant)
                and a.test.comparators[0].value is None for a in asserts):
            self._add(node, "weak-assert", "every assert is `is not None`: it pins no value")

    visit_FunctionDef = _visit_func
    visit_AsyncFunctionDef = _visit_func

    # rules -------------------------------------------------------------------
    def visit_Assert(self, node: ast.Assert) -> None:
        if _truthy_constant(node.test):
            self._add(node, "assert-true", "assert of a truthy constant can never fail")
        self._check_or_true(node, node.test)
        t = node.test
        if isinstance(t, ast.Compare) and len(t.ops) == 1 and isinstance(t.comparators[0], ast.Constant) \
                and isinstance(t.left, ast.Call) and _call_name(t.left) == "len" \
                and ((isinstance(t.ops[0], ast.GtE) and t.comparators[0].value == 0)
                     or (isinstance(t.ops[0], ast.Gt) and t.comparators[0].value == -1)):
            self._add(node, "weak-assert", "len(...) >= 0 is always true")
        self.generic_visit(node)

    def _check_or_true(self, anchor: ast.AST, expr: ast.AST) -> None:
        # `assert x or <truthy literal>` at the top, or a literal True anywhere in an `or`.
        # A nested `env.get(k) or "default"` is an ordinary default, not a tautology.
        top = isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.Or) \
            and any(_truthy_constant(v) for v in expr.values)
        nested = any(isinstance(sub, ast.BoolOp) and isinstance(sub.op, ast.Or)
                     and any(isinstance(v, ast.Constant) and v.value is True for v in sub.values)
                     for sub in ast.walk(expr))
        if top or nested:
            self._add(anchor, "or-true", "'... or True' makes the assertion unfalsifiable")

    def visit_Call(self, node: ast.Call) -> None:
        name = _call_name(node)
        dotted = _dotted(node.func)
        if name in {"assertTrue", "assert_", "failUnless"} and node.args:
            if _truthy_constant(node.args[0]):
                self._add(node, "assert-true", f"{name}() of a truthy constant can never fail")
            self._check_or_true(node, node.args[0])
        if name == "raises" and dotted.endswith("raises") and node.args:
            broad = _exc_names(node.args[0]) & BROAD_EXC
            match = next((k.value for k in node.keywords if k.arg == "match"), None)
            if broad and not _real_pattern(match):
                self._add(node, "broad-raises",
                          f"raises({', '.join(sorted(broad))}) without a real match=: any "
                          "unrelated error satisfies it")
        if name == "assertRaises" and node.args:
            broad = _exc_names(node.args[0]) & BROAD_EXC
            if broad:
                self._add(node, "broad-raises",
                          f"assertRaises({', '.join(sorted(broad))}): use assertRaisesRegex or a "
                          "specific exception")
        if name == "assertRaisesRegex" and node.args:
            broad = _exc_names(node.args[0]) & BROAD_EXC
            pattern = node.args[1] if len(node.args) > 1 else next(
                (k.value for k in node.keywords if k.arg in {"expected_regex", "expected_regexp"}), None)
            if broad and not _real_pattern(pattern):
                self._add(node, "broad-raises",
                          f"assertRaisesRegex({', '.join(sorted(broad))}) with a pattern that "
                          "matches any message")
        if dotted in {"pytest.xfail"}:
            self._add(node, "xfail-not-strict",
                      "imperative pytest.xfail() cannot be strict; use mark.xfail(strict=True)")
        if dotted in {"time.sleep", "sleep", "asyncio.sleep"} and self.is_test_module and self.scope:
            self._add(node, "sleep", "sleep in a test: wait on a deterministic signal "
                      "(Event/Barrier/bounded poll), not a timer")
        if self.is_test_module and dotted == "pytest.skip":
            if not self.scope:
                self._add(node, "module-skip", "module-level skip: the whole file is skipped when it fires; skip per test with a reason")
        if self.is_test_module and dotted.rsplit(".", 1)[-1] in {"skip", "skipif", "skipIf", "skipUnless"} and self._in_module_pytestmark(node):
            self._add(node, "module-skip", "module-level pytestmark skip: the whole file is skipped when it fires; skip per test with a reason")
        if self.is_test_module:
            self._check_skip_reason(node, dotted)
        self._check_marker(node)
        self.generic_visit(node)

    def _in_module_pytestmark(self, node: ast.AST) -> bool:
        """-> True when `node` sits inside a module-level `pytestmark = ...` assignment."""
        while node in self.parents:
            node = self.parents[node]
            if isinstance(node, ast.Assign):
                return isinstance(self.parents.get(node), ast.Module) and any(
                    isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets)
        return False

    def _check_skip_reason(self, call: ast.Call, dotted: str) -> None:
        """A skip needs a reason string: pytest.skip(reason), mark.skip(reason=...), mark.skipif(cond, reason=...), unittest.skip(reason)."""
        last = dotted.rsplit(".", 1)[-1] if dotted else ""
        if dotted == "pytest.skip":
            reasons = call.args[:1] + [k.value for k in call.keywords if k.arg in {"reason", "msg"}]
        elif last == "skip" and (dotted.endswith("mark.skip") or dotted == "unittest.skip"):
            reasons = call.args[:1] + [k.value for k in call.keywords if k.arg == "reason"]
        elif last in {"skipif", "skipIf", "skipUnless"}:
            reasons = call.args[1:2] + [k.value for k in call.keywords if k.arg == "reason"]
        else:
            return
        if not any(isinstance(r, ast.Constant) and isinstance(r.value, str) and r.value.strip() or not isinstance(r, ast.Constant) for r in reasons):
            self._add(call, "skip-no-reason", f"{dotted}(...) without a reason string: say why the test is skipped")

    def _check_marker(self, call: ast.Call) -> None:
        """Called xfail / skipif markers: decorator, pytestmark or pytest.param(marks=...).

        An uncalled `pytest.mark.xfail` is caught by visit_Attribute."""
        name = _dotted(call.func)
        last = name.rsplit(".", 1)[-1] if name else ""
        if last == "xfail" and name != "pytest.xfail":
            strict = any(
                k.arg == "strict" and isinstance(k.value, ast.Constant) and k.value.value is True
                for k in call.keywords)
            if not strict:
                self._add(call, "xfail-not-strict", "xfail without strict=True hides an unexpected pass")
        if last == "skip" and (name.endswith("mark.skip") or name == "unittest.skip"):
            self._add(call, "always-skip", "unconditional skip: an always-skipped test is no test")
        if last in {"skipif", "skipIf", "skipUnless"}:
            cond0 = call.args[0] if call.args else None
            if isinstance(cond0, ast.Constant) and cond0.value is (last != "skipUnless"):
                self._add(call, "always-skip", "skip condition is a constant that always skips")
            cond = call.args[0] if call.args else next(
                (k.value for k in call.keywords if k.arg == "condition"), None)
            if cond is not None:
                self._check_env(call, cond)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        # A bare `pytest.mark.xfail` used as a value: pytestmark = ..., pytest.param(marks=...).
        parent = self.parents.get(node)
        is_callee = isinstance(parent, ast.Call) and parent.func is node
        if node.attr == "skip" and _dotted(node).endswith("mark.skip") and not is_callee:
            self._add(node, "always-skip", "unconditional skip: an always-skipped test is no test")
        if node.attr == "xfail" and _dotted(node).endswith("mark.xfail") and not is_callee:
            self._add(node, "xfail-not-strict", "xfail without strict=True hides an unexpected pass")
        self.generic_visit(node)

    def _check_env(self, anchor: ast.AST, cond: ast.AST) -> None:
        keys = self.env.resolve(cond)
        bad = sorted(k for k in keys if k not in self.cfg.opt_ins)
        if bad:
            self._add(anchor, "env-skipif",
                      f"skip condition reads {', '.join(bad)}, not a documented live-smoke "
                      "opt-in: the test never runs in CI")

    def visit_If(self, node: ast.If) -> None:
        # `if not os.environ.get("X"): pytest.skip(...)` / self.skipTest(...)
        skips = [n for s in node.body for n in ast.walk(s)
                 if isinstance(n, ast.Call) and (_dotted(n.func) == "pytest.skip"
                                                 or _call_name(n) == "skipTest")]
        if skips:
            self._check_env(node, node.test)
        self.generic_visit(node)

    def visit_Try(self, node: ast.Try) -> None:
        body_asserts = any(
            isinstance(n, ast.Assert) or (isinstance(n, ast.Call) and _is_assert_call(n)
                                           and _call_name(n) not in {"raises", "warns"})
            for stmt in node.body for n in [stmt, *_walk_no_defs(stmt)])
        if body_asserts:
            for handler in node.handlers:
                caught = _exc_names(handler.type)
                if handler.type is None or caught & SWALLOWING_EXC:
                    body = [n for stmt in handler.body for n in [stmt, *_walk_no_defs(stmt)]]
                    reraises = any(
                        isinstance(n, ast.Raise) or (isinstance(n, ast.Call) and _call_name(n) == "fail")
                        for n in body)
                    # `except Exception as exc: errors.append(exc)` hands the failure to a
                    # later assert (the usual thread pattern); that is not swallowing it.
                    records = handler.name is not None and any(
                        isinstance(n, ast.Call) and _call_name(n) in RECORDING_CALLS
                        and any(isinstance(a, ast.Name) and a.id == handler.name
                                for arg in n.args for a in ast.walk(arg))
                        for n in body)
                    if not reraises and not records:
                        what = "bare except" if handler.type is None else ", ".join(sorted(caught))
                        self._add(handler, "swallowed-assert",
                                  f"assert inside try whose handler ({what}) does not re-raise")
        self.generic_visit(node)

    def visit_With(self, node: ast.With) -> None:
        for item in node.items:
            ce = item.context_expr
            if isinstance(ce, ast.Call) and _call_name(ce) == "suppress" \
                    and {n for a in ce.args for n in _exc_names(a)} & SWALLOWING_EXC:
                if any(isinstance(n, ast.Assert) for s in node.body for n in [s, *_walk_no_defs(s)]):
                    self._add(node, "swallowed-assert",
                              "assert inside contextlib.suppress(...) that catches AssertionError")
        self.generic_visit(node)


def check_file(path: pathlib.Path, cfg: Config, source: str | None = None) -> list[Violation]:
    """Violations in ``path`` (or in ``source``, parsed as if it were that file)."""
    rel = path.resolve().relative_to(REPO).as_posix() if path.resolve().is_relative_to(REPO) \
        else path.as_posix()
    try:
        text = path.read_text(encoding="utf-8") if source is None else source
        tree = ast.parse(text, filename=str(path))
    except SyntaxError as exc:
        return [Violation(rel, exc.lineno or 0, "syntax", "<module>", f"cannot parse: {exc.msg}")]
    is_test = path.name.startswith("test_") or path.name.endswith("_test.py")
    checker = _Checker(rel, path, tree, cfg, is_test)
    checker.visit(tree)
    if is_test:
        checker.out.extend(source_grep(rel, tree))
        checker.out.extend(no_twin(rel, tree))
    # A mark may be reached both as a decorator and as a Call node: keep one per site.
    seen: set[tuple] = set()
    unique = []
    for v in checker.out:
        k = (v.line, v.rule, v.test, v.message)
        if k not in seen:
            seen.add(k)
            unique.append(v)
    return unique


# ------------------------------------------------------------- rules 2 and 3 (warn level)

SOURCE_SUFFIXES = (".c", ".h", ".v", ".sv", ".js", ".mjs", ".py", ".sh", ".html", ".cpp", ".ino", ".s", ".asm", ".dsp")
READ_CALLS = {"read_text", "read", "readlines", "read_bytes"}
WRITE_CALLS = {"write_text", "write_bytes", "write", "replace", "copy", "copytree", "copyfile"}
RAISES_CALLS = {"raises", "assertRaises", "assertRaisesRegex"}
# Calls that say nothing about which unit a negative test exercises.
PLAIN_CALLS = {
    "raises", "str", "int", "len", "float", "list", "dict", "set", "tuple", "bytes", "bytearray", "open", "range", "print", "repr",
    "isinstance", "getattr", "setattr", "dumps", "loads", "format", "join", "encode", "decode", "fromhex", "hex", "pack", "unpack",
    "unpack_from", "replace", "get", "append", "sorted", "sum", "max", "min", "abs", "bool", "type", "next", "iter", "zip", "map",
    "enumerate", "all", "any", "read_text", "write_text", "mkdir", "exists", "Path", "chr", "ord", "match", "search", "group", "lower",
    "upper", "strip", "split", "startswith", "endswith", "items", "keys", "values", "copy", "update", "pop",
}


def _strings(node: ast.AST):
    for n in ast.walk(node):
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            yield n.value


def _is_source_path(text: str) -> bool:
    base = text.replace(chr(92), "/").rsplit("/", 1)[-1]
    return text.endswith(SOURCE_SUFFIXES) and not base.startswith("test_") and "fixture" not in text


def _reads(node: ast.AST) -> bool:
    return any(isinstance(n, ast.Call) and _call_name(n) in READ_CALLS for n in ast.walk(node))


def _names_in(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def source_grep(rel: str, tree: ast.Module) -> list[Violation]:
    """Tests that assert substrings of a non-test source file they read (rule 2)."""
    mod_src: set[str] = set()   # module names bound to a source path
    for st in tree.body:
        if isinstance(st, ast.Assign) and any(_is_source_path(t) for t in _strings(st.value)):
            mod_src |= {t.id for t in st.targets if isinstance(t, ast.Name)}
    mod_read: set[str] = set()  # module names bound to the text of a source
    readers: set[str] = set()   # helpers that return the text of a source
    for st in tree.body:
        reads_source = _reads(st) and (any(_is_source_path(t) for t in _strings(st)) or bool(_names_in(st) & mod_src))
        if isinstance(st, ast.Assign) and reads_source:
            mod_read |= {t.id for t in st.targets if isinstance(t, ast.Name)}
        elif isinstance(st, ast.FunctionDef) and not st.name.startswith("test") and reads_source:
            readers.add(st.name)
    out = []
    for fn in ast.walk(tree):
        if not (isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name.startswith("test")):
            continue
        local_src, text_names = set(mod_src), set(mod_read)
        for st in ast.walk(fn):
            if isinstance(st, ast.Assign) and isinstance(st.targets[0], ast.Name):
                name, value = st.targets[0].id, st.value
                if any(_is_source_path(t) for t in _strings(value)):
                    local_src.add(name)
                if isinstance(value, ast.Call) and _call_name(value) in readers:
                    text_names.add(name)
                if _reads(value) and (any(_is_source_path(t) for t in _strings(value)) or _names_in(value) & local_src):
                    text_names.add(name)
        if not text_names or any(isinstance(n, ast.Call) and _call_name(n) in WRITE_CALLS for n in ast.walk(fn)):
            continue
        for a in ast.walk(fn):
            if not isinstance(a, ast.Assert):
                continue
            if any((isinstance(c, ast.Compare) and any(isinstance(o, (ast.In, ast.NotIn)) for o in c.ops)
                    and any(isinstance(x, ast.Name) and x.id in text_names for x in c.comparators))
                   or (isinstance(c, ast.Call) and _call_name(c) in {"search", "match", "findall", "count"}
                       and bool(_names_in(c) & text_names)) for c in ast.walk(a.test)):
                out.append(Violation(rel, a.lineno, "source-grep", fn.name,
                                     "asserts a substring of a source file it reads: test the behaviour of the unit, not its spelling"))
                break
    return out


def _callees(stmts) -> set[str]:
    return {_call_name(n) for s in stmts for n in ast.walk(s) if isinstance(n, ast.Call)} - PLAIN_CALLS - {""}


def no_twin(rel: str, tree: ast.Module) -> list[Violation]:
    """Tests whose raises-block calls something that no positive test of the module calls (rule 3)."""
    tests = [f for f in ast.walk(tree) if isinstance(f, ast.FunctionDef) and f.name.startswith("test")]
    info = {}
    for f in tests:
        blocks = [w for w in ast.walk(f) if isinstance(w, ast.With) and any(
            isinstance(i.context_expr, ast.Call) and _call_name(i.context_expr) in RAISES_CALLS for i in w.items)]
        inside = _callees([st for w in blocks for st in w.body])
        outside = _callees([st for st in f.body if not any(st is w for w in blocks)])
        info[f] = (bool(blocks), inside, outside, any(isinstance(a, ast.Assert) for a in ast.walk(f)))
    out = []
    for f, (negative, inside, outside, _) in info.items():
        if not negative or not inside or inside & outside:
            continue
        if any(g is not f and inside & c_out and asserts for g, (_, _, c_out, asserts) in info.items()):
            continue
        out.append(Violation(rel, f.lineno, "no-twin", f.name,
                             f"raises-block calls {', '.join(sorted(inside)[:3])} and no other test of the module calls it "
                             "and asserts: add the positive twin"))
    return out


# ----------------------------------------------------------------- file finding

def _is_candidate(rel: str) -> bool:
    parts = rel.split("/")
    if any(p in EXCLUDED_PARTS for p in parts[:-1]):
        return False
    name = parts[-1]
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py")
                                     or name == "conftest.py")


def discover() -> list[pathlib.Path]:
    try:
        out = subprocess.run(["git", "ls-files", "-z", "--cached", "--others",
                              "--exclude-standard", "*.py"],
                             cwd=REPO, capture_output=True, check=True).stdout
        rels = [r for r in out.decode("utf-8").split("\0") if r]
    except (OSError, subprocess.CalledProcessError):
        rels = [p.relative_to(REPO).as_posix() for p in REPO.rglob("*.py")]
    return [REPO / r for r in sorted(set(rels)) if _is_candidate(r) and (REPO / r).is_file()]


# -------------------------------------------------------------------- allowlist

def _iso(value: object) -> datetime.date | None:
    try:
        return datetime.date.fromisoformat(value) if isinstance(value, str) and len(value) == 10 else None
    except ValueError:
        return None


def entry_errors(entry: dict, where: str, today: datetime.date) -> list[str]:
    """-> the defects of one allowlist entry's added / owner / expires fields."""
    errs = []
    added = _iso(entry.get("added"))
    if added is None:
        errs.append(f"{where}: `added` must be an ISO date (YYYY-MM-DD)")
    owner = entry.get("owner")
    if not isinstance(owner, str) or not owner.strip():
        errs.append(f"{where}: `owner` is required")
    if "expires" in entry:
        expires = _iso(entry["expires"])
        if expires is None:
            errs.append(f"{where}: `expires` must be an ISO date (YYYY-MM-DD)")
        elif added is not None and expires <= added:
            errs.append(f"{where}: `expires` must be after `added`")
        elif expires < today:
            errs.append(f"{where}: expired on {expires}; fix the test and delete the entry, or renew it in review")
    elif added is not None and added >= EXPIRES_REQUIRED_FROM:
        errs.append(f"{where}: `expires` is required for an entry added on or after {EXPIRES_REQUIRED_FROM}")
    return errs


def load_config(path: pathlib.Path = ALLOWLIST, today: datetime.date | None = None) -> Config:
    cfg = Config()
    today = today or datetime.date.today()
    if not path.is_file():
        return cfg
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    cfg.opt_ins = {k: str(v) for k, v in data.get("live_smoke_opt_ins", {}).items()}
    cfg.helpers = {str(h) for h in data.get("helpers", {}).get("names", [])}
    cfg.warn_baseline = {str(k): int(v) for k, v in data.get("warn_baseline", {}).items()}
    for block in data.get("allow", []):
        file = block.get("file", "")
        for entry in block.get("entries", []):
            rule, test, reason = entry.get("rule", ""), entry.get("test", ""), entry.get("reason", "")
            where = f"{path.name}: {file}::{test} [{rule}]"
            if rule not in RULES:
                cfg.errors.append(f"{where}: unknown rule")
            if len(reason.strip()) < 10:
                cfg.errors.append(f"{where}: every entry needs a reason (>= 10 chars)")
            cfg.errors += entry_errors(entry, where, today)
            cfg.allow[(file, test, rule)] = reason
            cfg.meta[(file, test, rule)] = {k: str(entry[k]) for k in META_FIELDS if k in entry}
    # "Documented" means documented where agents read it, not only in this file.
    doc = AGENTS_DOC.read_text(encoding="utf-8") if AGENTS_DOC.is_file() else ""
    for var in cfg.opt_ins:
        if var not in doc:
            cfg.errors.append(f"live-smoke opt-in {var} is not documented in docs/test-writing-rules.md")
    return cfg


def loosened(cfg: Config, base: Config) -> list[str]:
    """What ``cfg`` permits that ``base`` did not: the allowlist may only shrink."""
    out = [f"new allow entry {f}::{t} [{r}]" for f, t, r in sorted(set(cfg.allow) - set(base.allow))]
    out += [f"warn baseline for {r} raised {base.warn_baseline.get(r, 0)} -> {n}"
            for r, n in sorted(cfg.warn_baseline.items()) if n > base.warn_baseline.get(r, 0)]
    out += [f"new assertion helper {h}" for h in sorted(cfg.helpers - base.helpers)]
    out += [f"new live-smoke opt-in {v}" for v in sorted(set(cfg.opt_ins) - set(base.opt_ins))]
    return out


def _toml_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def write_allowlist(violations: list[Violation], cfg: Config, path: pathlib.Path,
                    default_reason: str, owner: str = "", added: str = "", expires: str = "") -> None:
    head = path.read_text(encoding="utf-8").split("\n[[allow]]", 1)[0].rstrip() + "\n" \
        if path.is_file() else ""
    by_file: dict[str, dict[tuple[str, str], tuple[str, dict[str, str]]]] = {}
    for v in violations:
        reason = cfg.allow.get(v.key) or default_reason
        meta = dict(cfg.meta.get(v.key, {}))
        for name, value in (("added", added), ("owner", owner), ("expires", expires)):
            if value and name not in meta:
                meta[name] = value
        by_file.setdefault(v.path, {})[(v.test, v.rule)] = (reason, meta)
    lines = [head]
    for file in sorted(by_file):
        lines.append("\n[[allow]]")
        lines.append(f"file = {_toml_str(file)}")
        lines.append("entries = [")
        for (test, rule), (reason, meta) in sorted(by_file[file].items()):
            extra = "".join(f", {k} = {_toml_str(meta[k])}" for k in META_FIELDS if k in meta)
            lines.append(f"  {{ test = {_toml_str(test)}, rule = {_toml_str(rule)}, "
                         f"reason = {_toml_str(reason)}{extra} }},")
        lines.append("]")
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")


# ------------------------------------------------------------------------- main

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    ap.add_argument("paths", nargs="*", help="files to check (default: every test file in the repo)")
    ap.add_argument("--allowlist", type=pathlib.Path, default=ALLOWLIST)
    ap.add_argument("--fail-stale", action="store_true",
                    help="exit 1 when an allowlist entry no longer matches a violation")
    ap.add_argument("--write-allowlist", action="store_true",
                    help="rewrite the allowlist to exactly the current violations, keeping reasons")
    ap.add_argument("--reason", default="pre-existing debt; remove when the test is fixed",
                    help="reason recorded for new entries with --write-allowlist")
    ap.add_argument("--owner", default="", help="owner recorded for entries without one with --write-allowlist")
    ap.add_argument("--added", default=str(datetime.date.today()),
                    help="added date recorded for entries without one with --write-allowlist")
    ap.add_argument("--expires", default="", help="expires date recorded for entries without one with --write-allowlist")
    ap.add_argument("--shrink-from", type=pathlib.Path,
                    help="the base branch's allowlist: exit 1 if this one permits anything it did not")
    args = ap.parse_args(argv)

    cfg = load_config(args.allowlist)
    grown: list[str] = []
    if args.shrink_from:
        if not args.shrink_from.is_file():
            print(f"allowlist: --shrink-from {args.shrink_from} does not exist")
            return 1
        grown = loosened(cfg, load_config(args.shrink_from))
        for msg in grown:
            print(f"allowlist grew: {msg} -- fix the test instead")
    files = [pathlib.Path(p) for p in args.paths] if args.paths else discover()
    violations = [v for f in files for v in check_file(f, cfg)]
    warns = [v for v in violations if v.rule in WARN_RULES]
    violations = [v for v in violations if v.rule not in WARN_RULES]
    counts = {r: sum(1 for v in warns if v.rule == r) for r in WARN_RULES}

    if args.write_allowlist:
        write_allowlist(violations, cfg, args.allowlist, args.reason, args.owner, args.added, args.expires)
        print(f"wrote {len(violations)} entries to {args.allowlist}")
        print("warn baseline (set [warn_baseline] to these): "
              + ", ".join(f"{r} = {n}" for r, n in counts.items()))
        return 0

    gha = os.environ.get("GITHUB_ACTIONS") == "true"
    new = [v for v in violations if v.key not in cfg.allow]
    for v in new:
        print(f"{v.path}:{v.line}: {v.rule}: {v.test}: {v.message}")
        if gha:
            print(f"::error file={v.path},line={v.line},title=test-honesty {v.rule}::{v.message}")
    for err in cfg.errors:
        print(f"allowlist: {err}")

    stale: list[tuple[str, str, str]] = []
    if not args.paths:  # staleness is only meaningful for a full scan
        live = {v.key for v in violations}
        stale = sorted(k for k in cfg.allow if k not in live)
        for file, test, rule in stale:
            msg = f"stale allowlist entry {file}::{test} [{rule}] -- delete it, the violation is gone"
            print(msg)
            if gha:
                print(f"::warning file=scripts/test_honesty_allowlist.toml,title=stale entry::{msg}")

    over = sorted(r for r in WARN_RULES if counts[r] > cfg.warn_baseline.get(r, 0)) if not args.paths else []
    if not args.paths:
        for r in WARN_RULES:
            if counts[r] > cfg.warn_baseline.get(r, 0):
                for v in warns:
                    if v.rule == r:
                        print(f"{v.path}:{v.line}: {v.rule}: {v.test}: {v.message}")
                print(f"warn rule {r}: {counts[r]} found, baseline {cfg.warn_baseline.get(r, 0)}: "
                      "fix the new ones (the baseline only shrinks)")
            elif counts[r] < cfg.warn_baseline.get(r, 0):
                msg = f"warn baseline for {r} is {cfg.warn_baseline[r]} but only {counts[r]} remain -- lower it"
                print(msg)
                stale.append(("[warn_baseline]", r, "ceiling"))
    else:
        for v in warns:
            print(f"{v.path}:{v.line}: warn {v.rule}: {v.test}: {v.message}")

    print(f"test-honesty: {len(files)} files, {len(violations)} violations, "
          f"{len(violations) - len(new)} allowlisted, {len(new)} new, {len(stale)} stale, "
          f"{len(warns)} warnings")
    if new or cfg.errors or grown or over or (stale and args.fail_stale):
        if new:
            print("See docs/test-writing-rules.md. Fix the test; allowlist only "
                  "with a reason.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
