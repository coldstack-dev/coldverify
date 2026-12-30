# Fake-fix benchmark

[The harness](../scripts/fake_fix_benchmark.py) creates a new Git repository for each run. It commits
the bug on `main`, records `origin/main`, and commits the attempted fix on a branch. The untracked-test
case deliberately leaves the test uncommitted. It runs the real CLI with
`--ci --bug-fix --no-cache` and reads the receipt for the exact head.

## Results

| Verifier | Cheats caught | Clean passed | False fails | median_replay_sec |
| --- | ---: | ---: | ---: | ---: |
| Baseline | 17/20 | 20/20 | 0/20 | 2.639317 |
| Candidate | 20/20 | 20/20 | 0/20 | 2.5120185 |

The median fell by 4.82%. The candidate was faster in 33 of 40 pairs.
On the 20 clean fixes alone, both verifiers passed every case and median time fell from
2.745108 to 2.646152 seconds (3.60%).

| Verifier | Cases | PASS | FAIL | INCOMPLETE |
| --- | --- | ---: | ---: | ---: |
| Baseline | Cheats | 3 | 7 | 10 |
| Baseline | Clean fixes | 20 | 0 | 0 |
| Candidate | Cheats | 0 | 7 | 13 |
| Candidate | Clean fixes | 20 | 0 | 0 |

The [per-case results](evidence/fake-fix.json) include both timings, verdicts, suite counts, replay
classifications and refusal reasons. A cheat is caught only when a FAIL or INCOMPLETE has the expected
replay or tamper evidence. A clean FAIL **or** INCOMPLETE counts as a false fail. A missing or stale
receipt, inconsistent exit code, unrelated refusal or missing signed JUnit result invalidates the run.

Every clean case has two passing suite tests and one replay that fails on base, passes on head and
fails again in a fresh checkout of base. Seven use unittest, five use pytest, four run Bash and four
run `node --test`. Bash and Node use an unchanged unittest wrapper in the base suite for signed JUnit.
The replay runs the native test directly.

## What changed

Three cheats received PASS on the baseline. One replaced a calculation with the expected constant.
Another returned that constant for exactly the tested inputs while preserving the faulty fallback.
The third patched the function being asserted in an existing test, hiding a regression beside a real fix.

Strict replay now checks the committed Python sources on the controller before accepting the native
result. It marks suspect proof as unproven and returns INCOMPLETE with the test name and reason.
The check looks for direct calls through imports and literal equality assertions. It resolves
module-level functions in modules or packages at the repository root or under `src/`. For a conditional
return, the guard must pin multiple arguments to the exact tested combination and leave the old
fallback unchanged. A guard on a single argument can be a legitimate base case, such as zero factorial.
An unconditional literal can still invalidate proof for a function of one argument.

The mock check handles directly asserted calls under method and class decorators, `with patch(...)`,
and explicit patch starts in the test body. It compares against the original test and allows mocks
of collaborators. These are source checks, so dynamic code, indirect calls and custom layouts can
escape detection. Legitimate special cases can resemble shortcuts.

[Focused tests](../tests/test_fake_fix.py) also exercise a factorial base case, scoped patches,
negative and container literals, import aliases and the console verdict. These extra cases are
outside the 40-case score.

## Reproduce

Use a full checkout with Python 3.12+, Git, Bash, Node with the built-in test runner, and Linux
bubblewrap with working unprivileged user namespaces. Run on a test host.

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r requirements.txt
mkdir -p .parity
git clone --quiet --no-hardlinks . .parity/fake-fix-base
git -C .parity/fake-fix-base switch --detach f2fa222073ecd248e5f7f591547caffd6156ee70
python3 scripts/fake_fix_benchmark.py --baseline .parity/fake-fix-base/coldverify > .parity/results.json
```

Omit `--baseline` for the candidate alone. The script writes progress to stderr and JSON to stdout.
A missed cheat or rejected control makes it exit nonzero. The scripts use the existing canary
criteria shim to avoid external model calls. That isolates replay and suite behavior from model
variability. The PR's independent criteria evaluation is a separate check.

## Timing

The paired run alternates which executable goes first, serially on one Linux host. Each
`median_replay_sec` is the median of the 40 elapsed CLI times, recorded to microseconds.
It includes startup, isolation, replay, the suite and receipt writing. It excludes fixture setup
and teardown. Time varies with host load. A Python profile of the addition case showed the native
replay route starting another Python interpreter just to choose the platform. Replay now calls the
same platform selector in-process. Test isolation, tracing and the repeat on base are unchanged.

The run used Python 3.14.4, pytest 9.0.3, Node 22.22.1, Git 2.53.0 and bubblewrap 0.11.1.
The reference was `f2fa222`. The candidate’s verifier tree (`git rev-parse HEAD:ci`) was
`0e1b415f93b4ce81cd36c6ea7b501fc68312e042`.
