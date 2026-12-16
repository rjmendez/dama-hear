#!/usr/bin/env python3
"""Flag commits that change source code and weaken its tests in the same commit (rule 9 of docs/test-writing-rules.md).

A test bent to match new code proves nothing: an emptied assertion, an exact count turned into a
`>=` floor, an expected value rewritten to whatever HEAD produces. Rule 9 forbids it unless the
weakening is declared. This script looks for it, per commit, in a revision range.

A commit is flagged when it modifies a non-test source file (.py .c .cpp .h .ino .v .sv .sh .js .mjs .ts)
AND, in a Python test file it also touches:

  * the number of assertions (`assert` statements and `assert*` calls) drops,
  * `==` comparisons inside asserts are replaced by ordering / membership comparisons,
  * skip / xfail markers are added, or
  * a new scripts/check_test_honesty.py violation appears;

or it deletes a Python test file. (Test files in other languages are not analysed.)

Declaring a weakening, never as a commit trailer (a trailer is not honoured):

  * a [[waive]] entry in scripts/test_weakening_allowlist.toml: `commit` (full 40-hex sha),
    `pr` (the PR number), `reason` (>= 10 chars), optional `path` (limits it to one test file);
  * or a line `Test-weakened: <test file path>: <reason>` in the PR body, given with --body FILE.

Usage:
    python3 scripts/check_test_weakening.py                      # origin/master..HEAD, report only
    python3 scripts/check_test_weakening.py --range A..B --strict --body PR_BODY.md

Exit 0 unless --strict is given and a commit is flagged, or the allowlist is malformed, or git fails.
"""
from __future__ import annotations

import argparse
import ast
import collections
import os
import pathlib
import re
import subprocess
import sys
import tomllib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import check_test_honesty as honesty  # noqa: E402

REPO = honesty.REPO
WAIVERS = REPO / "scripts" / "test_weakening_allowlist.toml"
SOURCE_EXT = (".py", ".c", ".cpp", ".h", ".ino", ".v", ".sv", ".sh", ".js", ".mjs", ".ts")
LOOSE_OPS = (ast.GtE, ast.LtE, ast.Gt, ast.Lt, ast.In)
BODY_LINE = re.compile(r"^\s*Test-weakened:\s*(\S+?)\s*:\s*(\S.{9,})$")
SHA40 = re.compile(r"^[0-9a-f]{40}$")


def _git(repo: pathlib.Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=True).stdout


def is_test_path(rel: str) -> bool:
    parts = rel.split("/")
    name = parts[-1]
    return ("tests" in parts[:-1] or "test" in parts[:-1] or name.startswith("test_")
            or name.endswith("_test.py") or name == "conftest.py")


def profile(source: str) -> collections.Counter:
    """Counts that a weakening moves: assertions, == vs loose compares, skip/xfail marks."""
    counts: collections.Counter = collections.Counter()
    skip_sites: set[tuple[int, int]] = set()  # a decorator call is both a Call and an Attribute: count the site once
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return counts
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            counts["asserts"] += 1
            for sub in ast.walk(node.test):
                if isinstance(sub, ast.Compare):
                    counts["eq"] += sum(isinstance(op, ast.Eq) for op in sub.ops)
                    counts["loose"] += sum(isinstance(op, LOOSE_OPS) for op in sub.ops)
        elif isinstance(node, ast.Call):
            name = honesty._call_name(node)
            if honesty._is_assert_call(node):
                counts["asserts"] += 1
                if name in {"assertEqual", "assertEquals", "assertListEqual", "assertDictEqual"}:
                    counts["eq"] += 1
                elif name in {"assertGreaterEqual", "assertLessEqual", "assertGreater",
                              "assertLess", "assertIn"}:
                    counts["loose"] += 1
            if name in {"skip", "skipif", "skipIf", "skipUnless", "xfail", "skipTest"}:
                skip_sites.add((node.lineno, node.col_offset))
        elif isinstance(node, ast.Attribute) and node.attr in {"skip", "xfail"} \
                and honesty._dotted(node).startswith("pytest.mark"):
            skip_sites.add((node.lineno, node.col_offset))
    counts["skips"] = len(skip_sites)
    return counts


def _show(repo: pathlib.Path, rev: str, path: str) -> str | None:
    try:
        return _git(repo, "show", f"{rev}:{path}")
    except subprocess.CalledProcessError:
        return None


def weakening_signals(repo: pathlib.Path, commit: str, path: str, cfg: honesty.Config) -> list[str]:
    old, new = _show(repo, f"{commit}^", path), _show(repo, commit, path)
    if old is None or new is None:
        return []
    before, after = profile(old), profile(new)
    out = []
    if after["asserts"] < before["asserts"]:
        out.append(f"assertions {before['asserts']} -> {after['asserts']}")
    if after["eq"] < before["eq"] and after["loose"] > before["loose"]:
        out.append(f"exact compares {before['eq']} -> {after['eq']} while loose compares "
                   f"{before['loose']} -> {after['loose']}")
    if after["skips"] > before["skips"]:
        out.append(f"skip/xfail markers {before['skips']} -> {after['skips']}")
    fake = repo / path
    old_v = {v.key[1:] for v in honesty.check_file(fake, cfg, old)}
    new_v = [v for v in honesty.check_file(fake, cfg, new) if v.key[1:] not in old_v]
    out.extend(f"new {v.rule} in {v.test}" for v in new_v)
    return out


class Waivers:
    """commit sha -> set of test paths it waives (None: every test file of that commit); path -> body reason."""

    def __init__(self) -> None:
        self.commits: dict[str, set[str] | None] = {}
        self.body: dict[str, str] = {}
        self.errors: list[str] = []

    def covers(self, commit: str, path: str) -> bool:
        if path in self.body:
            return True
        if commit not in self.commits:
            return False
        paths = self.commits[commit]
        return paths is None or path in paths


def load_waivers(path: pathlib.Path, body: pathlib.Path | None) -> Waivers:
    w = Waivers()
    if path.is_file():
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        for i, e in enumerate(data.get("waive", [])):
            where = f"{path.name}: [[waive]] #{i + 1}"
            commit, pr, reason = e.get("commit", ""), e.get("pr"), str(e.get("reason", ""))
            if not isinstance(commit, str) or not SHA40.match(commit):
                w.errors.append(f"{where}: `commit` must be a full 40-hex sha")
                continue
            if not isinstance(pr, int) or isinstance(pr, bool) or pr <= 0:
                w.errors.append(f"{where}: `pr` must be the PR number (a positive integer)")
            if len(reason.strip()) < 10:
                w.errors.append(f"{where}: `reason` must say why (>= 10 chars)")
            p = e.get("path")
            if p is not None and (not isinstance(p, str) or not p):
                w.errors.append(f"{where}: `path` must be a non-empty string")
                continue
            if p is None:
                w.commits[commit] = None
            elif w.commits.get(commit, set()) is not None:
                w.commits.setdefault(commit, set()).add(p)  # type: ignore[union-attr]
    if body is not None:
        for line in body.read_text(encoding="utf-8").splitlines():
            m = BODY_LINE.match(line)
            if m:
                w.body[m.group(1)] = m.group(2).strip()
    return w


def check_commit(repo: pathlib.Path, commit: str, cfg: honesty.Config, waivers: Waivers) -> list[str]:
    status = _git(repo, "diff-tree", "--no-commit-id", "-r", "--name-status", "--no-renames", commit)
    changes = [line.split("\t", 1) for line in status.splitlines() if "\t" in line]
    if not any(not is_test_path(p) and p.endswith(SOURCE_EXT) for _, p in changes):
        return []
    signals = []
    for state, path in changes:
        if not (path.endswith(".py") and is_test_path(path)) or waivers.covers(commit, path):
            continue
        if state == "D" and honesty._is_candidate(path):
            signals.append(f"{path}: test file deleted")
        elif state == "M":
            signals.extend(f"{path}: {s}" for s in weakening_signals(repo, commit, path, cfg))
    return signals


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    ap.add_argument("--range", default="origin/master..HEAD", help="git revision range")
    ap.add_argument("--strict", action="store_true", help="exit 1 when a commit is flagged")
    ap.add_argument("--body", type=pathlib.Path, help="PR body file with `Test-weakened: <path>: <reason>` lines")
    ap.add_argument("--repo", type=pathlib.Path, default=REPO, help="git work tree to check")
    ap.add_argument("--waivers", type=pathlib.Path, default=None, help="waiver file (default: <repo>/scripts/test_weakening_allowlist.toml)")
    args = ap.parse_args(argv)
    repo = args.repo
    waivers = load_waivers(args.waivers or repo / "scripts" / "test_weakening_allowlist.toml", args.body)
    if waivers.errors:
        for e in waivers.errors:
            print(f"check_test_weakening: {e}")
        return 1
    try:
        commits = _git(repo, "rev-list", "--reverse", "--no-merges", args.range).split()
    except subprocess.CalledProcessError as exc:
        print(f"check_test_weakening: cannot list {args.range}: {exc.stderr.strip()}")
        return 1
    cfg = honesty.load_config()
    gha = os.environ.get("GITHUB_ACTIONS") == "true"
    flagged = 0
    for commit in commits:
        signals = check_commit(repo, commit, cfg, waivers)
        if not signals:
            continue
        flagged += 1
        subject = _git(repo, "log", "-1", "--format=%h %s", commit).strip()
        print(f"{subject}: changes source and weakens tests (full sha {commit})")
        for s in signals:
            print(f"    {s}")
        if gha:
            print(f"::warning title=test weakened with source change::{subject}: " + "; ".join(signals))
    if flagged:
        print("declare an intended weakening in scripts/test_weakening_allowlist.toml "
              "([[waive]] commit, pr, reason) or as `Test-weakened: <path>: <reason>` in the PR body")
    print(f"test-weakening: {len(commits)} commits checked, {flagged} flagged")
    return 1 if flagged and args.strict else 0


if __name__ == "__main__":
    sys.exit(main())
