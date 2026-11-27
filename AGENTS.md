# Coldverify for agents

Coldverify checks a code change and writes a receipt that says PASS, FAIL or INCOMPLETE with the evidence.
Never call a change verified without a PASS receipt for the current commit.

1. Install: from a clone, `pipx install .` (Python 3.12+, Linux or macOS, `git`), or run `python3 coldverify` there.
2. Check the install: `coldverify --version --json` prints the version and commit.
3. First command, in the repository you changed: `coldverify --ci --claim 'what the change does'`.
   It runs the tests (`.fleet/verify.sh`, else npm, pytest, unittest, Cargo or Go) and writes `.cold/`.
4. Read the verdict from `.cold/verify-receipt.json` (`result`, then `checks`), not from the console.
5. A bare `coldverify` exits 2 (`"reason": "missing-verification-skill"` with `--json`) until the repository
   has a verification skill. Make one with `skills/create-verification-skill/SKILL.md`.

| Exit | Meaning |
| --- | --- |
| 0 | PASS or success |
| 1 | FAIL, findings or a refusal |
| 2 | INCOMPLETE or an error; never treat it as a pass |

Ask the user before `--publish-check` (it posts a check run to GitHub), before committing the workflow that
`coldverify init` writes, and before running it on code you would not run yourself: the tests run as your user.

Maintaining this repository (private repository only): read `MAINTAINING.md` first.
