# Test-writing rules

The same rules as rjmendez/bma360dx-firmware. CI job `test honesty` enforces the mechanical part.

1. Assert exact values.
2. Never stub the unit under test, and never assert on the text of its source.
3. Give every negative test a positive twin.
4. Use recording stubs, not raising ones.
5. No error or degraded output counts as a pass.
6. `pytest.raises(SpecificError, match=...)`.
8. A known bug is `xfail(strict=True)`, never an assertion that pins it.
9. Do not weaken a test in the commit that changes the code it tests.
10. Run a mutation and see the test go red.
11. Wait for a deterministic signal, not a `sleep`.

(Rule numbers are the ones the checker messages cite; 7 is not used here.)

## Checks

| check | run | fails on |
|---|---|---|
| honesty | `python scripts/check_test_honesty.py --fail-stale` | a violation not in `scripts/test_honesty_allowlist.toml`, a warn count above its ceiling, a stale or expired entry |
| shrink-only | `--shrink-from <base allowlist>` | an entry, ceiling, helper or opt-in the base branch did not have |
| weakening | `python scripts/check_test_weakening.py --range origin/main..HEAD --strict` | a commit that changes source and drops assertions, loosens `==`, adds skip/xfail or deletes a test |

The allowlist is the debt present when the gate was added. It only shrinks: fix a listed test and
delete its entry. Entries expire.

An intended weakening is declared as `Test-weakened: <test file>: <reason>` in the PR body, or in
`scripts/test_weakening_allowlist.toml` (`commit`, `pr`, `reason`), never as a commit trailer.
