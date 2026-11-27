# coldverify

"Tests pass" is not proof that a fix changed anything. Coldverify checks a code change the way a reviewer would: it
reproduces the failure on the base commit, runs the change in a clean environment, and writes a receipt that says PASS,
FAIL or INCOMPLETE with the evidence. It is for developers and coding agents who must show that a change does what it claims.

```text
## coldverify FAIL
| check  | result | why                                                   |
| claim  | PASS   | claim stated                                          |
| repro  | FAIL   | repro tests did not fail on base and pass on head     |
| tests  | PASS   | 42 tests ran fresh and passed                         |
```

No telemetry. Coldverify itself talks to GitHub (through `gh` to read the PR and post checks, and the GitHub API when
`GITHUB_TOKEN` is set) and to the checkout's `origin` remote, which may be any git host, to fetch a missing base or head
commit. Your test setup may download dependencies. Remote backends and `--deployed` reach only the hosts you name. The
acceptance-criteria verifier sends the PR claim, the proof test names and the flow observations to the model provider
you set up, and that model can read the base and head source.

## Install

Coldverify needs Python 3.12 or newer on Linux or macOS, `git`, and no Python packages. Outside a GitHub Actions pull-request event, a strict run also needs `gh`, logged in (`gh auth login` or `GH_TOKEN`), to find the branch's PR. Without it the receipt check is INCOMPLETE. A checkout with no git remote (and no `GH_REPO`) has no PR, so there the receipt check does not need `gh`.

Explicit mode (`--base`, `--head`, `--test-command`) and strict Linux local repro and flows require `bubblewrap` (`apt install bubblewrap`) and permission to create an unprivileged user namespace. If the sandbox cannot start, the check reports INCOMPLETE. Setup may fetch dependencies. Replay and local flows run without network access. Each native replay sandbox gets a fresh writable 64 MiB tmpfs at `/tmp`, which requires bubblewrap's `--size` option.

With an older Python, `pip` and `pipx` refuse to install Coldverify, and `python3 coldverify` exits 2 with the version it found. `coldverify --version` prints the version and the commit it was built from.

From a clone, with no install step:

```sh
git clone https://github.com/coldstack-dev/coldverify.git
cd coldverify
python3 coldverify --version
```

With pipx, from that clone:

```sh
pipx install .
pipx ensurepath
coldverify --version
```

Open a new shell after `pipx ensurepath` if `coldverify` is not found yet. `pipx install` works where `pip install` is refused as an externally managed environment (PEP 668), as on Ubuntu 24.04. `requirements.txt` is only for this repository's tests (`jsonschema` checks the receipt schema).

Inside a virtual environment, `pip` installs it the same way:

```sh
python3 -m pip install .
```

To pin it, check out an exact commit in the clone (`git checkout --detach <commit>`) before installing. Under the `cold` umbrella, its tool line is
`coldverify https://github.com/coldstack-dev/coldverify.git python3 coldverify --help`.

## First run

1. In a Git repository with tests, run `coldverify --ci`. Without `.fleet/verify.sh` it finds the tests itself
   (npm, pytest, unittest, Cargo or Go) and runs them in a fresh copy of the commit.
2. Read `.cold/verify-receipt.json` (or `.cold/verify-receipt.md`). `result` is the verdict and `checks` says why.
   Coldverify writes its receipt, trace and history under `.cold/` in that repository.
3. Make a project verification skill with `skills/create-verification-skill/SKILL.md`. A bare `coldverify` exits 2
   (`"reason": "missing-verification-skill"` with `--json`) until a `.<agent>/skills/verify-*/SKILL.md` exists.

A first run without a claim or a PR is INCOMPLETE: pass `--claim 'what the change does'`, and run it on a branch whose
base is `origin/main` so the repro has a base to compare with.

## Use GitHub Actions without Coldbox

Run `coldverify init` in your Git checkout and commit the generated
`.github/workflows/coldverify.yml`. The command refuses to overwrite that file.
The workflow runs on pushes and manual dispatches on GitHub-hosted Linux.
It installs a pinned Coldverify release.
It runs the suite fresh and requires a repro for bug fixes in compatibility
mode. Use a separate strict Coldverify run to verify a claim and write a receipt.

To format an existing receipt for a PR comment, run
`coldverify proof-card .cold/verify-receipt.json`. The card shows the receipt's
verdict, commit, check results, and recorded before/after observations.
For a deployed receipt, the card names the live target and the commit that
supplied the flows.

## Run it as ColdStack's verify gate

[ColdStack](https://coldstack.dev) is a set of local-first developer tools for coding agents; its `cold verify` command runs Coldverify. Run `coldverify` from the target checkout. Without `--ci` it first needs a project verification skill, a `.<agent>/skills/verify-*/SKILL.md` in the checkout made with `skills/create-verification-skill`, and exits 2 until one exists; `--ci` skips that step for scripted runs. It accepts every flag of ColdStack's verify gate (`--bug-fix`, `--no-repro-reason`, `--ci`, `--no-cache`, `--gate`, `--preview`/`--explain-skips`), so that gate can run `exec coldverify --compat ARGS`. When no runner is configured, the recipe and the repro run on this machine. A runner is configured when `COLD_VERIFY_HOST` is set or the checkout points at a GitHub repository of the optional policy file's `owner`. A checkout outside a Coldbox guest runs in a fresh Coldbox VM: `coldbox vm up` on this machine when `coldbox` is on `PATH`, otherwise over ssh on `COLD_VERIFY_HOST` (or the optional policy file's `coldbox_host`), whose Coldbox admission places the VM. The VM is deleted afterwards, on failure and interrupt too; one orphaned by an interrupted `vm up` is deleted by Coldbox's reaper after its TTL (2 h). If neither answers, the run is INCOMPLETE and names the host; it never falls back to this machine or to another runner. The run ships this checkout's `ci/` with it, so nothing else needs to be installed in the VM.

`COLD_VERIFY_BACKEND` overrides that choice for Linux checkouts. Both the repro and the suite then run on it, and the receipt records it as `environment.backend` and `environment.isolation`:

| Value | Runs on |
| --- | --- |
| `local` | this machine |
| `ssh:<host>` | `<host>` over `ssh -o BatchMode=yes`; it needs `python3` and `git`, and `<host>` must be the machine's own hostname, not an IP address or ssh alias (#87) |
| `container:<image>` | a throwaway container from `<image>` (`docker`, else `podman`), removed afterwards; the image needs `python3` and `git` |
| `coldbox` | a disposable Coldbox VM (`coldbox vm up`, `vm exec`, `vm down`), over ssh on `COLD_VERIFY_HOST` (or the policy file's `coldbox_host`) when `coldbox` is not on `PATH` |
| `coldbox-api` | the suite: a Coldbox job VM through `coldbox api`, on the same host as `coldbox`. It checks for `cold.exec/v0` before submitting, then polls and fetches terminal evidence by submission ID. It runs the repo's `coldbox checks` on the pushed `HEAD` commit, so the checkout must be clean, and it waits up to 2 hours. It returns no signed JUnit XML, so a strict run's tests are INCOMPLETE; use it with `--compat` or `ci/fleet-verify.sh`. That is also why `coldbox` does not switch to the API on its own: today's strict PASS would become INCOMPLETE, and a repo with `.fleet/verify.sh` but no `coldbox.toml` verify command would fail `coldbox checks`. A `failed` submission, a timeout or any verdict but pass or fail is INCOMPLETE. Validated records are saved under `.cold/coldbox-evidence/<id>.json` in the checkout. When Coldbox has no `api` subcommand, the suite runs as with `coldbox`. An API without the version contract is INCOMPLETE. The repro always runs as with `coldbox` |

A backend that can't be started or reached makes the run `INCOMPLETE`, never `PASS`. Only the operator's environment sets the backend; nothing in the checkout can.

By default Coldverify is stricter than ColdStack's verify gate: a run is PASS only with a claim, at least one proof test that fails by assertion on base (exit 1) and passes on head (exit 0) with qualifying evidence that it ran changed production code (or a linked flow with base and head observations when there are no new or changed test cases), fresh steps, a real test count from JUnit XML that coldverify's test adapter signed, a verify recipe the change did not add, edit or delete (deleting every recipe is allowed) (see `docs/verify-trace.md`), no deleted test file or case, no added skip or xfail marker, no removed or changed assertion in a pre-existing test, and a PR `## Claim` that still matches the verified claim (`checks.tamper`, see `docs/verify-receipt.md`), and acceptance criteria that each have a covering proof test or observed flow (`checks.criteria`). An independent verifier writes those criteria from the claim and the base code only: `--builder-model MODEL` (repeat for each model that built the change) names the builders. When the run has a PR, the `Builder-Model: MODEL` lines anywhere in its description, `## Claim` included, must name the same models, or the criteria are INCOMPLETE before any model call; a `Builder-Model:` line alone never chooses a verifier, because the PR author writes it. For a regular strict run, the builder identity depends on whoever passes `--builder-model`. ColdStack's model router picks an `auditor/verifier` model that is none of them, and `codex exec` runs it read-only, once to derive the criteria and once, fresh, to link each one to the tests or flow observations that prove it. With the default route, a missing builder identity, `cold`, or `codex` leaves the criteria INCOMPLETE. Coldbox CI guests hold no model credential by design, so in a guest `checks.criteria` is always INCOMPLETE and points to the separate `coldverify criteria` check. That one result is the exception to the criteria rules above: it does not count toward a guest's verdict, and the verdict's reason then always contains `criteria not evaluated in a CI guest`, so a guest PASS never means criteria were covered (its shared evidence record stays `incomplete`, see `docs/evidence.md`). Outside a guest, criteria count as usual. Only a root-owned `/etc/coldbox/host` naming a listed host makes a guest; `COLDBOX_GUEST=0` can turn guest mode off but nothing in the environment can turn it on.

A trusted host (not a CI job) makes that check with `coldverify --criteria-check PR [--publish-check]`: it reads the PR description and commits from GitHub, looks up the repository and PR number in the database of T3 Code, the agent app that records which model built each PR, (`~/.t3/userdata/statev2.sqlite`, opened read-only), excludes the linked builder model, and returns INCOMPLETE before any model call if the record is missing, unreadable, or conflicting, takes the proof test names as untrusted input from the newest strict GitHub Actions receipt comment, which must end with a `<!-- coldverify repro: {json} -->` block matching the PR's base, head and claim (at most 200, and each file must exist inside the head snapshot), derives and links the criteria the same way, prints the result JSON and, with `--publish-check`, posts it as a `coldverify criteria` check run on the head (success only for PASS). `--publish-check` is refused in GitHub Actions and Coldbox guests. The check is informational: nothing may require or gate on it until #79 gives it a publisher other workflows cannot imitate. The host criteria check ignores `Builder-Model:` lines, including inside the claim. Run it under the host account that can read T3 state. Builder identity relies on the PR links the builder or operator records in that T3 instance. It applies to the whole PR. Threads linked to the same PR must agree on the builder model.

`--bug-fix` changes nothing because a repro is always required. Selected tests that pass on both sides are acceptance tests; identical non-zero exits are unchanged tests. Neither counts as proof. A test that fails on base and passes on head runs once more in a second checkout of the same base, prepared the same way; if it does not fail there again it is `flaky` and never proof, and without a proof the repro is FAIL. A strict Python 1/0 test is proof only when its replay process runs a changed non-test line inside a function, bound to the pinned head file and reported under a per-run signature (`docs/verify-trace.md`); otherwise it is `unproven`. If a new feature's test fails on base because it reads a name the head adds (base exit 3) and passes on head while running a changed line, it is `missing-on-base` and counts as proof. The tests run even when the repro fails. Any assertion failure on head, lost base pass, or unresolved base assertion failure makes the repro FAIL. Classifications appear in output and evidence. Steps are never reused unless `--cache` is given, and `--no-cache` overrides `--cache`. With `--cache`, a `normal`-risk change reuses the test run of a trusted PASS receipt (a Coldbox App `coldverify receipt` check run) only when its tree, recipe and environment hashes all match, and the receipt says `reused from <check run URL>`; a `high`-risk change always runs the suite fresh. Inside GitHub Actions or a Coldbox guest, strict `--cache` is refused (INCOMPLETE) because the CI suite must run fresh. Each strict run also appends a line to the clone's receipt archive, and `coldverify --history` shows which proof strategy produced which verdict for which change type (`docs/verify-receipt.md#archive`). The receipt's `suggestion` names the newest earlier PASS for the same paths and whether this run used its proofs; it never changes the verdict.

Vitest repro uses the package's prepared `node_modules` in the checkout where Coldverify runs. Run the repository's setup before Coldverify. Base and head must have the same dependencies. Strict proof uses a prepared `@vitest/coverage-v8` or `@vitest/coverage-istanbul` provider to check that the selected test runs a changed production line beyond what the test file runs during collection.

In a GitHub Actions job with `checks: write`, `--publish-check` posts workflow evidence as a `coldverify receipt` check run. `coldverify --require-receipt` requires a check from the Coldbox App with a host-verified criteria PASS. The gate compares the published receipt with the current PR head, repro base, suite commit and tree, and claim. Before opening a PR, pass the current `--claim` explicitly. See [trusted receipt and merge gate](docs/verify-receipt.md#trusted-receipt-and-merge-gate). For an agent's Stop hook, `coldverify --stop-hook` exits 0 only when the last local receipt is a PASS for the current commit with nothing uncommitted or untracked, and exits 2 with the reason otherwise (once per turn: a turn the hook already continued may stop with a warning); it runs nothing (see [stop hook](docs/verify-receipt.md#stop-hook)).

`coldverify --deployed URL_OR_HOST` verifies a live deployment instead of a change: it runs the project's flows that read `COLD_DEPLOYED_TARGET` once against that target and writes the same receipt, with no repro or tests. The flows must only read from the target (see `docs/verify-receipt.md`).

In a GitHub Actions job, a strict `--ci` run without `--publish-check` is the merge gate: it exits 1 when the test suite is missing, fails, or is incomplete, declared flows fail or could not run, the secret scan or lesson checks find something (`docs/fast-lane.md`), or a bug fix has no test that fails on base and passes on head (what `--compat` accepts; a proof that runs no changed line still counts here, while the receipt says `INCOMPLETE`) and no `--no-repro-reason`: it then says "this PR is marked as a fix; add a test that fails without your change and passes with it". A PR is a bug fix when its title or branch starts with `fix` (`fix:`, `fix/`, `fix-`, `fix_` or the word), or its description has a line `Bug fix: yes` or `Type: bug`, or says it fixes a bug or fixed the bug; labels do not count. A PR that is not a fix avoids this by not using those words. Every other run exits 0, and the receipt still says `INCOMPLETE` or `FAIL` with the reason, so a docs, config or refactor change merges without a proof test while its receipt stays honest.

`--compat` gives ColdStack's verify gate's verdicts instead. The repro runs only for a bug fix: a `fix` title or branch, a bug-fix line in the PR body, or `--bug-fix`. A bug fix without a red-then-green repro fails (exit 1) unless `--no-repro-reason` opts out. No claim is read and no receipt is written or posted. The exit code is the recipe's, whether or not it printed a test count, and steps are reused unless `--no-cache` is given.

Other products read a strict run's verdict from `.cold/verify-evidence.json` in the shared ColdStack format, and cleaners read the owner and expiry of every evidence directory from its `.cold-artifact.json`; see `docs/evidence.md`.

### JSON output

Add `--json` to write a single object with `schema_version: 1` and
`exit_code` to stdout. A bare run without a verification skill also
has `"reason": "missing-verification-skill"`. Help stays in plain text. Diagnostics and recipe
output go to stderr.
Version, history, criteria, and host receipt commands include their
structured output in `data` when available. Host integrations should
keep using the raw manifest and check payload without `--json`.

Exit 0 reports success, 1 reports findings or refusal, and 2 reports
incomplete work or an error. With `--json`, an unrecognized recipe
exit from `--preview` or `--compat` becomes 2 and stderr names the
original code. Plain `--preview` and `--compat` still forward the
recipe's code. The strict `--ci` merge gate keeps its exit codes.
Plain host receipt commands keep their protocol exits, including 3
when the host refuses the command or the checkout does not match.
For the verification verdict, read the receipt.

### Use a standalone criteria verifier

On a trusted Linux host, pass the adapter and the identities of the verifier and each builder.

```sh
coldverify --ci --claim 'Describe the expected behavior' --builder-model builder-model \
  --criteria-verifier local verifier-model default /absolute/path/to/verifier
```

Supply the adapter from outside the checkout and its Git directory. The caller
vouches that the executable uses the declared provider, model, and effort.
Coldverify records those values in the receipt and excludes the builder models.

The adapter reads one UTF-8 JSON request from stdin with `provider`, `model`,
`effort`, `prompt`, and `schema` fields. It writes one JSON object matching
`schema` to stdout and exits zero. Coldverify starts a fresh Bubblewrap process
for each request. The current directory is a read-only snapshot of the base
for derivation or the head for linking. Use a self-contained executable or a
script with an interpreter in the system's `/bin` or `/usr/bin`. The sandbox
provides standard Linux executable and library directories and `/dev`. The
adapter runs offline with a minimal environment and no inherited credentials.

Missing identity, a sandbox that cannot confine the adapter, and malformed
replies produce an INCOMPLETE criteria check. This option supplies the
standalone criteria check. The separate PR criteria service and high-risk
sign-off use ColdStack's model router with `codex exec`, as described above.

## Check a suite on a Coldbox host

On a Coldbox host with `coldbox run --trusted-suite` support, run `coldverify --trusted-suite /path/to/suite.json`
from the checkout using a trusted installation of Coldverify. Select a JSON suite outside the candidate checkout.
Each case has an `argv` array and an expected `stdout` string. Coldbox runs committed `HEAD` in an offline VM and
compares the output on the host. Coldverify checks the host receipt against the commit, tree, and suite hash.
The command exits 0 for a confirmed pass with a positive test count, 1 for an observed failure, or 2 if it cannot
verify the outcome. Coldbox stores the receipt on the host. Coldverify prints its path for a confirmed pass or
failure. Use `coldverify --ci` for the full claim and receipt workflow.

## Run the tests

```sh
python3 -m pip install -r requirements.txt
python3 scripts/run_tests.py
```

`scripts/run_tests.py` runs every test under `tests/` in its own process, one per CPU (`--jobs N` to change). CI runs the suite through `.fleet/verify.sh`, which calls this runner, inside one strict coldverify run; each test writes JUnit XML signed by coldverify's test adapter. It fails if no test is found, if any test fails, or if a discovered test neither ran nor was skipped by its class or module fixture (which `unittest discover` also accepts). Tests that check wall-clock time carry `@run_alone` from `tests/run_alone.py` and run one at a time after the rest, so the other tests cannot slow them down. It prints the slowest tests. `cd tests && python3 -m unittest discover -p "test*.py"` still runs the suite serially.

## Limitations

- Linux and macOS only, Python 3.12 or newer. Windows and WSL are refused.
- A strict PASS needs evidence that covers the claim. Changes without a qualifying proof test or observed flow are FAIL or INCOMPLETE.
- Acceptance criteria need ColdStack's model router (`cold`) and the Codex CLI (`codex`), or a trusted standalone adapter.
- The recipe runs as the same user as the verifier, so a hostile change can tamper with the verifier's outputs. Run it on code you are willing to execute, ideally in a disposable VM or container backend.
- Remote backends (`ssh:`, `container:`, `coldbox`) need those tools installed and reachable; a backend that cannot start makes the run INCOMPLETE, never PASS.
