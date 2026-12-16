"""Self-test of the repo-root scripts/check_test_weakening.py (rule 9 of docs/test-writing-rules.md): every case builds a real git repo in
tmp_path, makes one commit that changes source and a test, and runs the checker on it. Each flagged case has a clean twin.
Run: python -m pytest -q tests/test_check_test_weakening.py"""

import importlib.util
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
spec = importlib.util.spec_from_file_location("check_test_weakening", SCRIPTS / "check_test_weakening.py")
W = importlib.util.module_from_spec(spec)
sys.modules["check_test_weakening"] = W
spec.loader.exec_module(W)

STRONG = "def test_a():\n    assert f() == 1\n    assert g() == 2\n"
SRC_OLD, SRC_NEW = "def f():\n    return 1\n", "def f():\n    return 2\n"


def git(repo, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=repo, capture_output=True,
                          text=True, check=True, timeout=60).stdout.strip()


def make_repo(tmp_path, src_path="pkg/mod.py", src_old=SRC_OLD, test_path="pkg/test_mod.py", test_old=STRONG):
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "master")
    for rel, text in ((src_path, src_old), (test_path, test_old)):
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    return repo


def change(repo, src_path="pkg/mod.py", src_new=SRC_NEW, test_path="pkg/test_mod.py", test_new=None, delete_test=False):
    (repo / src_path).write_text(src_new, encoding="utf-8")
    if delete_test:
        (repo / test_path).unlink()
    elif test_new is not None:
        (repo / test_path).write_text(test_new, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "change")
    return git(repo, "rev-parse", "HEAD")


def run(repo, *extra, waivers=None):
    cmd = [sys.executable, str(SCRIPTS / "check_test_weakening.py"), "--repo", str(repo), "--range", "HEAD~1..HEAD",
           "--waivers", str(waivers or repo / "none.toml"), *extra]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    return r.returncode, r.stdout


@pytest.mark.parametrize("name,test_new,signal", [
    ("dropped assert", "def test_a():\n    assert f() == 1\n", "pkg/test_mod.py: assertions 2 -> 1"),
    ("== became >=", "def test_a():\n    assert f() >= 1\n    assert g() == 2\n",
     "pkg/test_mod.py: exact compares 2 -> 1 while loose compares 0 -> 1"),
    ("skip added", "import pytest\n@pytest.mark.skip(reason='later')\ndef test_a():\n    assert f() == 1\n    assert g() == 2\n",
     "pkg/test_mod.py: skip/xfail markers 0 -> 1"),
    ("or True", "def test_a():\n    assert f() == 1\n    assert g() == 2 or True\n", "pkg/test_mod.py: new or-true in test_a"),
])
def test_a_weakened_test_with_a_source_change_is_flagged(tmp_path, name, test_new, signal):
    repo = make_repo(tmp_path)
    sha = change(repo, test_new=test_new)
    rc, out = run(repo, "--strict")
    assert rc == 1, out
    assert out.splitlines()[1:2] == [f"    {signal}"], out
    assert f"full sha {sha}" in out
    assert out.splitlines()[-1] == "test-weakening: 1 commits checked, 1 flagged"


@pytest.mark.parametrize("name,test_new", [
    ("strengthened", STRONG + "    assert h() == 3\n"),
    ("unchanged", None),
    ("assert moved, same count", "def test_a():\n    assert g() == 2\n    assert f() == 1\n"),
])
def test_a_test_that_is_not_weakened_is_clean(tmp_path, name, test_new):
    repo = make_repo(tmp_path)
    change(repo, test_new=test_new)
    rc, out = run(repo, "--strict")
    assert (rc, out.splitlines()[-1]) == (0, "test-weakening: 1 commits checked, 0 flagged"), out


def test_deleting_the_test_file_with_a_source_change_is_flagged_and_a_kept_file_is_not(tmp_path):
    repo = make_repo(tmp_path)
    change(repo, delete_test=True)
    rc, out = run(repo, "--strict")
    assert (rc, out.splitlines()[1]) == (1, "    pkg/test_mod.py: test file deleted"), out
    kept = make_repo(tmp_path / "twin")
    change(kept)
    assert run(kept, "--strict")[0] == 0


def test_a_test_file_with_bytes_outside_the_windows_code_page_is_read_as_utf8(tmp_path):
    note = "# d\u010f\n"  # U+010F is C4 8F in UTF-8; 8F is undefined in cp1252, the default pipe encoding of a Windows python
    repo = make_repo(tmp_path, test_old=note + STRONG)
    sha = change(repo, test_new=note + "def test_a():\n    assert f() == 1\n")
    rc, out = run(repo, "--strict")
    assert (rc, out.splitlines()[1:2]) == (1, ["    pkg/test_mod.py: assertions 2 -> 1"]), out
    assert f"full sha {sha}" in out
    kept = make_repo(tmp_path / "twin", test_old=note + STRONG)
    change(kept)
    rc, out = run(kept, "--strict")
    assert (rc, out.splitlines()[-1]) == (0, "test-weakening: 1 commits checked, 0 flagged"), out


def test_a_weakened_test_without_a_source_change_is_not_this_rules_business(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "pkg/test_mod.py").write_text("def test_a():\n    assert f() == 1\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "weaker test only")
    rc, out = run(repo, "--strict")
    assert (rc, out.splitlines()[-1]) == (0, "test-weakening: 1 commits checked, 0 flagged"), out


def test_a_c_source_change_counts_as_a_source_change(tmp_path):
    repo = make_repo(tmp_path, src_path="zynq/egress/bs_x.c", src_old="int f(void){return 1;}\n", test_path="zynq/egress/test/test_x.py")
    change(repo, src_path="zynq/egress/bs_x.c", src_new="int f(void){return 2;}\n", test_path="zynq/egress/test/test_x.py",
           test_new="def test_a():\n    assert f() == 1\n")
    rc, out = run(repo, "--strict")
    assert (rc, out.splitlines()[1]) == (1, "    zynq/egress/test/test_x.py: assertions 2 -> 1"), out


@pytest.mark.parametrize("src", ["firmware/n/n.ino", "firmware/n/n.cpp"])
def test_a_firmware_change_counts_as_a_source_change(tmp_path, src):
    repo = make_repo(tmp_path, src_path=src, src_old="int f(){return 1;}\n")
    change(repo, src_path=src, src_new="int f(){return 2;}\n", test_new="def test_a():\n    assert f() == 1\n")
    rc, out = run(repo, "--strict")
    assert (rc, out.splitlines()[1]) == (1, "    pkg/test_mod.py: assertions 2 -> 1"), out


def test_a_doc_change_is_not_a_source_change(tmp_path):
    repo = make_repo(tmp_path, src_path="docs/NOTES.md", src_old="old\n")
    change(repo, src_path="docs/NOTES.md", src_new="new\n", test_new="def test_a():\n    assert f() == 1\n")
    rc, out = run(repo, "--strict")
    assert (rc, out.splitlines()[-1]) == (0, "test-weakening: 1 commits checked, 0 flagged"), out


def test_without_strict_a_flag_reports_and_exits_zero(tmp_path):
    repo = make_repo(tmp_path)
    change(repo, test_new="def test_a():\n    assert f() == 1\n")
    rc, out = run(repo)
    assert rc == 0
    assert out.splitlines()[-1] == "test-weakening: 1 commits checked, 1 flagged"


# ---------------------------------------------------------------------------------------------------------- declarations
def waiver_file(tmp_path, body):
    p = tmp_path / "waivers.toml"
    p.write_text(body, encoding="utf-8")
    return p


WEAK = "def test_a():\n    assert f() == 1\n"


def test_an_allowlist_entry_for_the_commit_silences_it_and_one_for_another_commit_does_not(tmp_path):
    repo = make_repo(tmp_path)
    sha = change(repo, test_new=WEAK)
    ok = waiver_file(tmp_path, f'[[waive]]\ncommit = "{sha}"\npr = 1234\nreason = "g() was removed in this change"\n')
    assert run(repo, "--strict", waivers=ok) == (0, "test-weakening: 1 commits checked, 0 flagged\n")
    other = waiver_file(tmp_path, f'[[waive]]\ncommit = "{"0" * 40}"\npr = 1234\nreason = "g() was removed in this change"\n')
    rc, out = run(repo, "--strict", waivers=other)
    assert (rc, out.splitlines()[1]) == (1, "    pkg/test_mod.py: assertions 2 -> 1"), out


def test_an_allowlist_entry_limited_to_a_path_covers_only_that_file(tmp_path):
    repo = make_repo(tmp_path)
    sha = change(repo, test_new=WEAK)
    on_path = waiver_file(tmp_path, f'[[waive]]\ncommit = "{sha}"\npr = 7\npath = "pkg/test_mod.py"\nreason = "g() was removed in this change"\n')
    assert run(repo, "--strict", waivers=on_path)[0] == 0
    off_path = waiver_file(tmp_path, f'[[waive]]\ncommit = "{sha}"\npr = 7\npath = "pkg/test_other.py"\nreason = "g() was removed in this change"\n')
    assert run(repo, "--strict", waivers=off_path)[0] == 1


def test_a_commit_trailer_does_not_silence_the_flag(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "pkg/mod.py").write_text(SRC_NEW, encoding="utf-8")
    (repo / "pkg/test_mod.py").write_text(WEAK, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "change\n\nTest-weakened-because: g() was removed")
    rc, out = run(repo, "--strict")
    assert (rc, out.splitlines()[1]) == (1, "    pkg/test_mod.py: assertions 2 -> 1"), out


def test_a_pr_body_line_with_a_reason_silences_its_path_and_a_line_without_one_does_not(tmp_path):
    repo = make_repo(tmp_path)
    change(repo, test_new=WEAK)
    body = tmp_path / "body.md"
    body.write_text("Summary\n\nTest-weakened: pkg/test_mod.py: g() was removed in this change\n", encoding="utf-8")
    assert run(repo, "--strict", "--body", str(body))[0] == 0
    body.write_text("Test-weakened: pkg/test_mod.py:\nTest-weakened: pkg/test_mod.py: short\nTest-weakened: pkg/test_x.py: g() was removed in this change\n",
                    encoding="utf-8")
    assert run(repo, "--strict", "--body", str(body))[0] == 1


@pytest.mark.parametrize("entry,message", [
    ('commit = "abc123"\npr = 5\nreason = "g() was removed in this change"', "[[waive]] #1: `commit` must be a full 40-hex sha"),
    (f'commit = "{"a" * 40}"\nreason = "g() was removed in this change"', "[[waive]] #1: `pr` must be the PR number (a positive integer)"),
    (f'commit = "{"a" * 40}"\npr = 5\nreason = "short"', "[[waive]] #1: `reason` must say why (>= 10 chars)"),
])
def test_a_malformed_allowlist_entry_fails_with_its_own_message(tmp_path, entry, message):
    repo = make_repo(tmp_path)
    change(repo)
    rc, out = run(repo, waivers=waiver_file(tmp_path, f"[[waive]]\n{entry}\n"))
    assert (rc, out.splitlines()) == (1, [f"check_test_weakening: test_weakening_allowlist.toml: {message}".replace("test_weakening_allowlist.toml", "waivers.toml")])


def test_a_bad_range_fails(tmp_path):
    repo = make_repo(tmp_path)
    rc, out = run(repo, "--strict")
    assert rc == 1
    assert out.startswith("check_test_weakening: cannot list HEAD~1..HEAD: fatal: ambiguous argument 'HEAD~1..HEAD'")


def test_the_committed_allowlist_is_well_formed():
    w = W.load_waivers(W.WAIVERS, None)
    assert w.errors == []
