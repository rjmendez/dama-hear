"""Self-test of the repo-root scripts/check_test_honesty.py: each bad fixture is flagged
with its exact rule id, each good twin passes, and disabling a rule turns its bad case green.
Run: python -m pytest -q tests/test_check_test_honesty.py"""

import dataclasses
import importlib.util
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("check_test_honesty", ROOT / "scripts" / "check_test_honesty.py")
H = importlib.util.module_from_spec(spec)
sys.modules["check_test_honesty"] = H
spec.loader.exec_module(H)

# rule id -> (bad source, good twin source)
CASES = {
    "or-true": ("def test_a():\n    x = 1\n    assert x == 2 or True\n", "def test_a():\n    x = 1\n    assert x == 1\n"),
    "assert-true": ("def test_a():\n    assert True\n", "def test_a():\n    assert 1 + 1 == 2\n"),
    "broad-raises": (
        "import pytest\ndef test_a():\n    with pytest.raises(ValueError):\n        int('x')\n",
        "import pytest\ndef test_a():\n    with pytest.raises(ValueError, match='invalid literal'):\n        int('x')\n",
    ),
    "swallowed-assert": (
        "def test_a():\n    try:\n        assert 1 == 2\n    except AssertionError:\n        pass\n",
        "def test_a():\n    try:\n        assert 1 == 1\n    except AssertionError:\n        raise\n",
    ),
    "no-assertions": ("def test_a():\n    x = 1 + 1\n", "def test_a():\n    x = 1 + 1\n    assert x == 2\n"),
    "xfail-not-strict": (
        "import pytest\n@pytest.mark.xfail(reason='bug')\ndef test_a():\n    assert 1 == 2\n",
        "import pytest\n@pytest.mark.xfail(strict=True, reason='bug')\ndef test_a():\n    assert 1 == 2\n",
    ),
    "env-skipif": (
        "import os, pytest\n@pytest.mark.skipif(not os.environ.get('SOME_VAR'), reason='x')\ndef test_a():\n    assert 1 == 1\n",
        "import sys, pytest\n@pytest.mark.skipif(sys.platform == 'nope', reason='x')\ndef test_a():\n    assert 1 == 1\n",
    ),
    "weak-assert": ("def test_a():\n    x = 1\n    assert x is not None\n", "def test_a():\n    x = 1\n    assert x is not None\n    assert x == 1\n"),
    "always-skip": (
        "import pytest\n@pytest.mark.skip(reason='later')\ndef test_a():\n    assert 1 == 1\n",
        "import sys, pytest\n@pytest.mark.skipif(sys.platform == 'nope', reason='x')\ndef test_a():\n    assert 1 == 1\n",
    ),
    "raising-stub": (
        "def test_a():\n    def stub():\n        raise AssertionError('called')\n    assert callable(stub)\n",
        "def test_a():\n    calls = []\n    def stub():\n        calls.append(1)\n    assert calls == []\n",
    ),
    "module-skip": (
        "import sys, pytest\npytestmark = pytest.mark.skipif(sys.platform == 'nope', reason='x')\ndef test_a():\n    assert 1 == 1\n",
        "import sys, pytest\n@pytest.mark.skipif(sys.platform == 'nope', reason='x')\ndef test_a():\n    assert 1 == 1\n",
    ),
    "skip-no-reason": (
        "import sys, pytest\n@pytest.mark.skipif(sys.platform == 'nope')\ndef test_a():\n    assert 1 == 1\n",
        "import sys, pytest\n@pytest.mark.skipif(sys.platform == 'nope', reason='x')\ndef test_a():\n    assert 1 == 1\n",
    ),
    "sleep": (
        "import time\ndef test_a():\n    time.sleep(1)\n    assert 1 + 1 == 2\n",
        "import threading\ndef test_a():\n    ev = threading.Event()\n    ev.set()\n    assert ev.wait(1) is True\n",
    ),
    "source-grep": (
        "import pathlib\ndef test_a():\n    text = pathlib.Path('zynq/egress/bs_x.c').read_text()\n    assert 'int f(void)' in text\n",
        "import pathlib\ndef test_a():\n    text = pathlib.Path('data/table.json').read_text()\n    assert 'int f(void)' in text\n",
    ),
    "no-twin": (
        "import pytest\ndef test_a():\n    with pytest.raises(ValueError, match='bad'):\n        build(0)\n",
        "import pytest\ndef test_a():\n    with pytest.raises(ValueError, match='bad'):\n        build(0)\ndef test_b():\n    assert build(1) == 2\n",
    ),
}
# The reported test name when it is not the plain test function.
EXPECT_TEST = {"raising-stub": "test_a::stub", "module-skip": "<module>"}

# xfail(strict=False) spelled out is as bad as no strict at all.
XFAIL_FALSE_BAD = "import pytest\n@pytest.mark.xfail(strict=False, reason='bug')\ndef test_a():\n    assert 1 == 2\n"
XFAIL_FALSE_GOOD = CASES["xfail-not-strict"][1]


def rules_in(tmp_path, source):
    f = tmp_path / "test_fixture.py"
    f.write_text(source, encoding="utf-8")
    return [(v.rule, v.test) for v in H.check_file(f, H.Config())]


def test_every_rule_has_a_case():
    assert sorted(CASES) == sorted(H.RULES)


@pytest.mark.parametrize("rule", sorted(CASES))
def test_bad_fixture_flagged_with_exact_rule(rule, tmp_path):
    assert rules_in(tmp_path, CASES[rule][0]) == [(rule, EXPECT_TEST.get(rule, "test_a"))]


@pytest.mark.parametrize("rule", sorted(CASES))
def test_good_twin_passes(rule, tmp_path):
    assert rules_in(tmp_path, CASES[rule][1]) == []


def test_mutation_disabling_broad_raises_goes_green(tmp_path, monkeypatch):
    bad = CASES["broad-raises"][0]
    assert rules_in(tmp_path, bad) == [("broad-raises", "test_a")]
    monkeypatch.setattr(H, "BROAD_EXC", set())
    assert rules_in(tmp_path, bad) == []


def test_mutation_disabling_assert_true_goes_green(tmp_path, monkeypatch):
    bad = CASES["assert-true"][0]
    assert rules_in(tmp_path, bad) == [("assert-true", "test_a")]
    monkeypatch.setattr(H, "_truthy_constant", lambda node: False)
    assert rules_in(tmp_path, bad) == []


def test_cli_exit_codes_new_vs_allowlisted(tmp_path):
    bad = tmp_path / "test_bad.py"
    bad.write_text(CASES["assert-true"][0], encoding="utf-8")
    good = tmp_path / "test_good.py"
    good.write_text(CASES["assert-true"][1], encoding="utf-8")
    cmd = [sys.executable, str(ROOT / "scripts" / "check_test_honesty.py")]
    r_bad = subprocess.run(cmd + [str(bad)], capture_output=True, text=True, timeout=60)
    r_good = subprocess.run(cmd + [str(good)], capture_output=True, text=True, timeout=60)
    assert r_bad.returncode == 1
    assert "assert-true: test_a" in r_bad.stdout
    assert r_good.returncode == 0
    assert "0 violations" in r_good.stdout


def test_repo_scan_has_no_new_or_stale_violations():
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_test_honesty.py"), "--fail-stale"], capture_output=True, text=True, timeout=240)
    assert r.returncode == 0, r.stdout[-2000:]
    assert ", 0 new, 0 stale" in r.stdout


def test_xfail_strict_false_flagged_and_strict_true_twin_passes(tmp_path):
    assert rules_in(tmp_path, XFAIL_FALSE_BAD) == [("xfail-not-strict", "test_a")]
    assert rules_in(tmp_path, XFAIL_FALSE_GOOD) == []


STALE_ALLOWLIST = (
    '[[allow]]\nfile = "gone/test_gone.py"\n'
    'entries = [ { test = "test_gone", rule = "assert-true", reason = "no longer present, must be reported stale", '
    'added = "2026-11-24", owner = "alice" } ]\n'
)


def _run_full_scan(tmp_path, allowlist_text, *flags):
    """Run the real CLI as a full scan (no path args) with a scratch allowlist."""
    al = tmp_path / "allow.toml"
    al.write_text(allowlist_text, encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check_test_honesty.py"), "--allowlist", str(al), *flags], capture_output=True, text=True, timeout=240
    )


def test_fail_stale_exits_1_on_stale_entry_and_without_flag_exits_0(tmp_path):
    # Build the full allowlist the repo needs plus one stale entry, so only staleness can fail.
    real = (ROOT / "scripts" / "test_honesty_allowlist.toml").read_text(encoding="utf-8")
    text = real + "\n" + STALE_ALLOWLIST
    with_flag = _run_full_scan(tmp_path, text, "--fail-stale")
    without = _run_full_scan(tmp_path, text)
    assert with_flag.returncode == 1
    assert "stale allowlist entry gone/test_gone.py::test_gone [assert-true]" in with_flag.stdout
    assert ", 0 new, 1 stale" in with_flag.stdout
    assert without.returncode == 0
    assert ", 0 new, 1 stale" in without.stdout
    clean = _run_full_scan(tmp_path, real, "--fail-stale")
    assert clean.returncode == 0
    assert ", 0 new, 0 stale" in clean.stdout


# --- warn-level rules and their baseline ratchet ---
def _scan(tmp_path, monkeypatch, capsys, baseline, *flags):
    src = tmp_path / "test_w.py"
    src.write_text("import time\ndef test_a():\n    time.sleep(1)\n    assert 1 + 1 == 2\n", encoding="utf-8")
    al = tmp_path / "allow.toml"
    al.write_text("[warn_baseline]\n" + baseline, encoding="utf-8")
    monkeypatch.setattr(H, "discover", lambda: [src])
    code = H.main(["--allowlist", str(al), *flags])
    return code, capsys.readouterr().out


def test_warn_rule_over_baseline_fails_and_at_baseline_passes(tmp_path, monkeypatch, capsys):
    code, out = _scan(tmp_path, monkeypatch, capsys, "sleep = 0\n")
    assert code == 1
    assert "warn rule sleep: 1 found, baseline 0" in out
    code, out = _scan(tmp_path, monkeypatch, capsys, "sleep = 1\n")
    assert code == 0
    assert "0 new, 0 stale, 1 warnings" in out


def test_warn_baseline_above_count_is_stale_only_with_fail_stale(tmp_path, monkeypatch, capsys):
    code, out = _scan(tmp_path, monkeypatch, capsys, "sleep = 2\n", "--fail-stale")
    assert code == 1
    assert "warn baseline for sleep is 2 but only 1 remain -- lower it" in out
    code, _ = _scan(tmp_path, monkeypatch, capsys, "sleep = 2\n")
    assert code == 0


def test_mutation_disabling_sleep_rule_goes_green(tmp_path, monkeypatch):
    bad = CASES["sleep"][0]
    assert rules_in(tmp_path, bad) == [("sleep", "test_a")]
    monkeypatch.setattr(H, "_dotted", lambda node: "")
    assert rules_in(tmp_path, bad) == []


# --- allowlist metadata (added / owner / expires) ---
TODAY = H.datetime.date(2026, 12, 15)


def _entry(**kw):
    base = {"rule": "assert-true", "test": "test_a", "reason": "pre-existing debt; fix it", "added": "2026-11-24", "owner": "alice"}
    base.update(kw)
    return base


def _errs(entry):
    return H.entry_errors(entry, "W", TODAY)


def test_complete_entry_has_no_errors_and_legacy_needs_no_expiry():
    assert _errs(_entry()) == []
    assert _errs(_entry(expires="2027-01-31")) == []


def test_missing_or_bad_added_is_rejected():
    assert _errs(_entry(added="")) == ["W: `added` must be an ISO date (YYYY-MM-DD)"]
    assert _errs(_entry(added="24/11/2026")) == ["W: `added` must be an ISO date (YYYY-MM-DD)"]
    e = _entry()
    del e["added"]
    assert _errs(e) == ["W: `added` must be an ISO date (YYYY-MM-DD)"]


def test_missing_or_blank_owner_is_rejected():
    assert _errs(_entry(owner="  ")) == ["W: `owner` is required"]
    e = _entry()
    del e["owner"]
    assert _errs(e) == ["W: `owner` is required"]


def test_expires_must_be_valid_after_added_and_not_past():
    assert _errs(_entry(expires="soon")) == ["W: `expires` must be an ISO date (YYYY-MM-DD)"]
    assert _errs(_entry(expires="2026-11-24")) == ["W: `expires` must be after `added`"]
    assert _errs(_entry(expires="2026-12-14")) == ["W: expired on 2026-12-14; fix the test and delete the entry, or renew it in review"]
    assert _errs(_entry(expires="2026-12-15")) == []  # the day itself is still valid


def test_new_entries_need_expires_from_the_cutover_date():
    assert _errs(_entry(added="2026-11-30")) == []
    assert _errs(_entry(added="2026-12-01")) == ["W: `expires` is required for an entry added on or after 2026-12-01"]
    assert _errs(_entry(added="2026-12-01", expires="2027-03-01")) == []


def _write_allow(tmp_path, entry_toml):
    p = tmp_path / "allow.toml"
    p.write_text('[[allow]]\nfile = "t/test_x.py"\nentries = [ ' + entry_toml + " ]\n", encoding="utf-8")
    return p


def test_load_config_reports_errors_and_keeps_meta(tmp_path):
    bad = _write_allow(tmp_path, '{ test = "test_a", rule = "assert-true", reason = "pre-existing debt" }')
    cfg = H.load_config(bad, today=TODAY)
    assert cfg.errors == [
        "allow.toml: t/test_x.py::test_a [assert-true]: `added` must be an ISO date (YYYY-MM-DD)",
        "allow.toml: t/test_x.py::test_a [assert-true]: `owner` is required",
    ]
    good = _write_allow(
        tmp_path, '{ test = "test_a", rule = "assert-true", reason = "pre-existing debt", added = "2026-11-24", owner = "alice", expires = "2027-01-01" }'
    )
    cfg = H.load_config(good, today=TODAY)
    assert cfg.errors == []
    assert cfg.meta[("t/test_x.py", "test_a", "assert-true")] == {"added": "2026-11-24", "owner": "alice", "expires": "2027-01-01"}


def test_write_allowlist_preserves_existing_meta_and_fills_only_missing(tmp_path):
    p = _write_allow(tmp_path, '{ test = "test_a", rule = "assert-true", reason = "pre-existing debt", added = "2026-11-24", owner = "alice" }')
    cfg = H.load_config(p, today=TODAY)
    src = tmp_path / "t" / "test_x.py"
    src.parent.mkdir()
    src.write_text("def test_a():\n    assert True\n\ndef test_b():\n    assert True\n", encoding="utf-8")
    vs = [dataclasses.replace(v, path="t/test_x.py") for v in H.check_file(src, cfg)]
    H.write_allowlist(vs, cfg, p, "new debt reason", owner="bob", added="2026-12-02", expires="2027-01-01")
    out = H.load_config(p, today=TODAY)
    assert out.errors == []
    assert out.meta[("t/test_x.py", "test_a", "assert-true")] == {"added": "2026-11-24", "owner": "alice", "expires": "2027-01-01"}
    assert out.meta[("t/test_x.py", "test_b", "assert-true")] == {"added": "2026-12-02", "owner": "bob", "expires": "2027-01-01"}


def test_repo_allowlist_has_no_metadata_errors():
    assert H.load_config(today=TODAY).errors == []


# --- skip rules: module-level skips and reason-less skips ---
MODULE_SKIPS = {
    "pytestmark skip": "import pytest\npytestmark = pytest.mark.skip(reason='x')\ndef test_a():\n    assert 1 == 1\n",
    "pytestmark list": "import sys, pytest\npytestmark = [pytest.mark.skipif(sys.platform == 'nope', reason='x')]\ndef test_a():\n    assert 1 == 1\n",
    "module-level pytest.skip": "import pytest\npytest.skip('no hardware', allow_module_level=True)\ndef test_a():\n    assert 1 == 1\n",
}


@pytest.mark.parametrize("name", sorted(MODULE_SKIPS))
def test_module_level_skip_forms_are_flagged(name, tmp_path):
    assert ("module-skip", "<module>") in rules_in(tmp_path, MODULE_SKIPS[name])


def test_skip_inside_a_test_is_not_module_level(tmp_path):
    src = "import pytest\ndef test_a():\n    if 1 + 1 == 3:\n        pytest.skip('never')\n    assert 1 == 1\n"
    assert rules_in(tmp_path, src) == []


REASONLESS = {
    "pytest.skip()": "import pytest\ndef test_a():\n    if 1 + 1 == 3:\n        pytest.skip()\n    assert 1 == 1\n",
    "mark.skip()": "import pytest\n@pytest.mark.skip()\ndef test_a():\n    assert 1 == 1\n",
}


@pytest.mark.parametrize("name", sorted(REASONLESS))
def test_reasonless_skip_calls_are_flagged(name, tmp_path):
    assert ("skip-no-reason", "test_a") in rules_in(tmp_path, REASONLESS[name])


def test_skip_with_a_positional_reason_has_a_reason(tmp_path):
    src = "import pytest\ndef test_a():\n    if 1 + 1 == 3:\n        pytest.skip('no card')\n    assert 1 == 1\n"
    assert rules_in(tmp_path, src) == []


def test_mutation_disabling_module_skip_goes_green(tmp_path, monkeypatch):
    bad = MODULE_SKIPS["pytestmark skip"]
    assert ("module-skip", "<module>") in rules_in(tmp_path, bad)
    monkeypatch.setattr(H._Checker, "_in_module_pytestmark", lambda self, node: False)
    assert ("module-skip", "<module>") not in rules_in(tmp_path, bad)


def test_a_mutation_test_that_edits_the_source_and_runs_it_is_not_a_source_grep(tmp_path):
    mutate = ("import pathlib\ndef test_a(tmp_path):\n    text = pathlib.Path('zynq/egress/bs_x.c').read_text()\n"
              "    assert 'int f(void)' in text\n    (tmp_path / 'm.c').write_text(text.replace('int f(void)', 'int g(void)'))\n")
    assert rules_in(tmp_path, mutate) == []
    assert rules_in(tmp_path, CASES["source-grep"][0]) == [("source-grep", "test_a")]


def test_a_negative_test_whose_callee_is_also_asserted_outside_the_raises_block_has_its_own_twin(tmp_path):
    own = "import pytest\ndef test_a():\n    assert build(1) == 2\n    with pytest.raises(ValueError, match='bad'):\n        build(0)\n"
    assert rules_in(tmp_path, own) == []
    assert rules_in(tmp_path, CASES["no-twin"][0]) == [("no-twin", "test_a")]


def test_mutation_disabling_source_grep_goes_green(tmp_path, monkeypatch):
    bad = CASES["source-grep"][0]
    assert rules_in(tmp_path, bad) == [("source-grep", "test_a")]
    monkeypatch.setattr(H, "source_grep", lambda rel, tree: [])
    assert rules_in(tmp_path, bad) == []


def test_mutation_disabling_no_twin_goes_green(tmp_path, monkeypatch):
    bad = CASES["no-twin"][0]
    assert rules_in(tmp_path, bad) == [("no-twin", "test_a")]
    monkeypatch.setattr(H, "no_twin", lambda rel, tree: [])
    assert rules_in(tmp_path, bad) == []


@pytest.mark.parametrize("path", ["zynq/egress/test/test_x.py", "zynq/fixtures/golden.py"])
def test_reading_a_test_file_or_a_fixture_is_not_a_source_grep(tmp_path, path):
    src = f"import pathlib\ndef test_a():\n    text = pathlib.Path('{path}').read_text()\n    assert 'int f(void)' in text\n"
    assert rules_in(tmp_path, src) == []
    assert rules_in(tmp_path, src.replace(path, "zynq/egress/bs_x.c")) == [("source-grep", "test_a")]


# --- the allowlist only shrinks (--shrink-from) ---
ENTRY = ('[[allow]]\nfile = "gone/test_gone.py"\nentries = [ { test = "test_gone", rule = "assert-true", '
         'reason = "pre-existing debt to remove", added = "2026-11-24", owner = "alice" } ]\n')


@pytest.mark.parametrize("grown,message", [
    (ENTRY, "new allow entry gone/test_gone.py::test_gone [assert-true]"),
    ("[warn_baseline]\nsleep = 2\n", "warn baseline for sleep raised 1 -> 2"),
    ('[helpers]\nnames = ["check"]\n', "new assertion helper check"),
])
def test_an_allowlist_that_grew_fails_and_the_unchanged_one_passes(tmp_path, monkeypatch, capsys, grown, message):
    base = tmp_path / "base.toml"
    base.write_text("[warn_baseline]\nsleep = 1\n", encoding="utf-8")
    now = tmp_path / "now.toml"
    text = grown if grown.startswith("[warn_baseline]") else "[warn_baseline]\nsleep = 1\n" + grown
    now.write_text(text, encoding="utf-8")
    good = tmp_path / "test_ok.py"
    good.write_text("def test_a():\n    assert 1 + 1 == 2\n", encoding="utf-8")
    monkeypatch.setattr(H, "discover", lambda: [good])
    assert H.main(["--allowlist", str(now), "--shrink-from", str(base)]) == 1
    assert f"allowlist grew: {message} -- fix the test instead" in capsys.readouterr().out
    assert H.main(["--allowlist", str(base), "--shrink-from", str(base)]) == 0
    assert "allowlist grew" not in capsys.readouterr().out


def test_an_allowlist_that_shrank_passes_and_a_missing_base_fails(tmp_path, monkeypatch, capsys):
    base = tmp_path / "base.toml"
    base.write_text("[warn_baseline]\nsleep = 1\n" + ENTRY, encoding="utf-8")
    now = tmp_path / "now.toml"
    now.write_text("[warn_baseline]\nsleep = 0\n", encoding="utf-8")
    monkeypatch.setattr(H, "discover", lambda: [])
    assert H.main(["--allowlist", str(now), "--shrink-from", str(base)]) == 0
    assert "allowlist grew" not in capsys.readouterr().out
    assert H.main(["--allowlist", str(now), "--shrink-from", str(tmp_path / "absent.toml")]) == 1
    assert "absent.toml does not exist" in capsys.readouterr().out


def test_an_ino_file_read_by_a_test_is_a_source_grep(tmp_path):
    src = ("import pathlib\ndef test_a():\n    text = pathlib.Path('firmware/hear_node/hear_node.ino').read_text()\n"
           "    assert 'void loop' in text\n")
    assert rules_in(tmp_path, src) == [("source-grep", "test_a")]
    assert rules_in(tmp_path, src.replace("firmware/hear_node/hear_node.ino", "data/table.json")) == []
