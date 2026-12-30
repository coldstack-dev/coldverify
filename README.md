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

No telemetry. Coldverify itself talks to GitHub (through `gh` to read the PR, and the GitHub API when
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

### See a proof on a demo

From your clone, make a small demo repository and compare its two commits. This needs only Python, `git` and Bash. It
runs offline, with no account, install or other CLI:

```sh
bash examples/two-commit-demo.sh ../coldverify-demo --prove
```

The script prints two commands to run: `cd` to the new directory, then `prove main..HEAD --require-repro` with your
clone's Coldverify. The card starts with `## Coldverify diff proof: PROVEN` and the command exits 0. In the demo, `main`
has a bug and a test that fails because of it, and the next commit fixes only the code.

`PROVEN` compares test runs on your machine. It is not a receipt or a sign-off. To try it on your own code, see
[Compare tests across commits](#compare-tests-across-commits).

Without `--prove`, the script makes a repository for `coldverify --ci` instead: `main` passes, and the fix commit adds
the regression test. It also commits the workflow from `coldverify init`, and it prints the commands to run. This check
needs `bubblewrap` on Linux. `repro` and `tests` pass, but the receipt is INCOMPLETE (exit 2): criteria need the true
builder model and an independent verifier, and a script wrote this change. `coldverify prove` reports `PASS_NO_REPRO`.

### Check your change

1. In a Git repository with tests, run `coldverify --ci`. Without `.fleet/verify.sh` it finds the tests itself
   (npm, pytest, unittest, Cargo or Go) and runs them in a fresh copy of the commit.
2. Read `.cold/verify-receipt.json` (or `.cold/verify-receipt.md`). `result` is the verdict and `checks` says why.
   Coldverify writes its receipt, trace and history under `.cold/` in that repository.
3. Make a project verification skill with `skills/create-verification-skill/SKILL.md`. A bare `coldverify` exits 2
   (`"reason": "missing-verification-skill"` with `--json`) until a `.<agent>/skills/verify-*/SKILL.md` exists.

A first run without a claim or a PR is INCOMPLETE: pass `--claim 'what the change does'`, and run it on a branch whose
base is `origin/main` so the repro has a base to compare with. On your machine, a PASS also needs
`--builder-model` and a criteria verifier; without ColdStack's, [pass your own](#use-a-standalone-criteria-verifier). For other reasons, see [When a receipt is INCOMPLETE](docs/verify-receipt.md#when-a-receipt-is-incomplete).

## Compare tests across commits

Run `coldverify prove` to compare test runs in two temporary Git worktrees. It
needs no verification skill or PR. Both worktrees use their own committed files,
so a test added in the same commit as the fix does not run on BASE. To get
`PROVEN`, commit the failing test first, then the fix, and start the range at the
test's commit.
Run it on repositories whose tests you trust to execute as your user.

```sh
coldverify prove
coldverify prove main..HEAD --require-repro
coldverify prove main...HEAD --full --json
```

Two dots use the commits as given. Three dots compare the merge base to the
right-hand commit. With no range, a feature branch uses the merge base with the
locally known default branch, if available. Other checkouts use `HEAD~1..HEAD`.
Use `--allow-dirty` to compare committed revisions while keeping local edits in
your checkout.

Coldverify detects pytest, unittest, Go, Cargo, and npm test scripts that run
Node's test runner, Vitest, or Jest. Python runs the full suite. For Go, it
includes packages that depend on the changed packages through code or test
imports. Use `--full` to run every Go package. Have the tools and dependencies
available to each worktree. The Vitest adapter requires Node 18.19+ on the 18.x
line or Node 20.6 and later.
Use `--test-command 'python3 -m pytest'` to supply a command that reports
individual test results. Coldverify splits the command into arguments without
shell expansion. BASE runs first by default. Use `--parallel` if the tests can
run concurrently, and `--timeout SECONDS` to set the per-run limit.

The five-line card shows both commits, test scope, test counts, exits, and wall
time. `--json` includes full SHAs, changed paths, per-test outcomes, and the IDs
of tests that reproduced on BASE and passed on HEAD.

| Verdict | Meaning | Exit |
| --- | --- | --- |
| `PROVEN` | The same test ID failed on BASE and passed on HEAD, and HEAD passed its run. | 0 |
| `PASS_NO_REPRO` | Both revisions passed. | 0, or 1 with `--require-repro` |
| `FAIL` | HEAD reported a test failure. | 1 |
| `INCOMPLETE` | The comparison lacked enough per-test evidence. | 2 |

Use `coldverify --ci` to verify a claim and write a receipt for CI.

## Check readiness and serve agents

`coldverify doctor [REPO]` checks Python, Git, toolchain versions, the
repository and its receipt. It works offline, writes nothing, and runs no tests
or repository code. Add `--json` for one versioned object.

| Exit | Meaning |
| --- | --- |
| 0 | Python and Git work, `REPO` is a Git worktree, and its receipt is not corrupt. The receipt may be missing or stale. |
| 1 | Python or Git is missing or too old, or the receipt is corrupt. |
| 2 | The arguments are invalid, or `REPO` is not a readable Git worktree. |

`coldverify status [REPO]` is a faster summary: `HEAD`, the working tree, the verdict and freshness of
`.cold/verify-receipt.json`, and which tools are on `PATH`. When no fresh `PASS` covers `HEAD`, or the working
tree has uncommitted changes, the text output adds a `Next` line with one step to take. There are two exceptions,
even with uncommitted changes: a fresh `PASS` for a deployed target gets no `Next` line, because it does not
describe the working tree, and a corrupt receipt gets an `Error` line instead. `status` is also offline and
read-only, and `--json` prints one versioned object without that line. Exit 0 means the status was read, even if
the receipt is missing, stale or `FAIL`. Exit 1 means Git is missing or the receipt is corrupt. Exit 2 means the
arguments are invalid, or `REPO`, its `HEAD` or its Git status cannot be read.

`coldverify mcp` gives an agent the same read-only access as an MCP server on
stdin and stdout. Its only tools are `verify_doctor`, `verify_receipt`,
`verify_proof_card`, `verify_history`, `verify_status` and [`verify_diff`](#compare-receipts). It accepts one JSON
message per line or `Content-Length` frames, and replies the same way. Add
`--repo PATH` to reject requests for any other repository:

```json
{"mcpServers": {"coldverify": {"command": "coldverify", "args": ["mcp", "--repo", "."]}}}
```

A `fresh` receipt is for the current `HEAD`. It does not cover uncommitted
changes, and only a `PASS` result means the change was verified.

## Add a GitHub Actions workflow

Run `coldverify init` in your Git checkout and commit the generated
`.github/workflows/coldverify.yml`. The command refuses to overwrite that file.
A clone and an installed package write the same file.

The job uses `runs-on: [self-hosted, coldbox]` and is written for Coldbox job VMs. It does not run on
GitHub-hosted runners: until a runner with both labels is available to your repository, it stays queued. The
runner needs `git`, Python 3.12 or newer, `apt-get` and passwordless `sudo`. The job installs `bubblewrap`,
Coldverify and its evidence scanner. The last two come from commits pinned in the file, not from the copy that ran `init`.

- On a pull request from the same repository, it verifies the PR's claim with a strict run and shows the proof card in the
  job summary. In a private repository it also uploads the screened evidence. Pull requests from forks are skipped.
- On a push or manual run, it runs the suite fresh in compatibility mode and requires a repro for bug fixes. It writes no
  receipt.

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
| `coldbox` | a disposable Coldbox VM (`coldbox vm up`, `vm exec`, `vm down`), over ssh on `COLD_VERIFY_HOST` (or the policy file's `coldbox_host`) when `coldbox` is not on `PATH`. When Coldbox refuses `vm up` only because the host has no room, Coldverify asks again every 15 seconds for up to 2 hours. Any other failed start, and anything after a VM starts, is never retried |
| `coldbox-api` | the suite: a Coldbox job VM through `coldbox api`, on the same host as `coldbox`. It checks for `cold.exec/v0` before submitting, then polls and fetches terminal evidence by submission ID. It runs the repo's `coldbox checks` on the pushed `HEAD` commit, so the checkout must be clean, and it waits up to 2 hours. It returns no signed JUnit XML, so a strict run's tests are INCOMPLETE; use it with `--compat` or `ci/fleet-verify.sh`. That is also why `coldbox` does not switch to the API on its own: today's strict PASS would become INCOMPLETE, and a repo with `.fleet/verify.sh` but no `coldbox.toml` verify command would fail `coldbox checks`. A `failed` submission, a timeout or any verdict but pass or fail is INCOMPLETE. Validated records are saved under `.cold/coldbox-evidence/<id>.json` in the checkout. When Coldbox has no `api` subcommand, the suite runs as with `coldbox`. An API without the version contract is INCOMPLETE. The repro always runs as with `coldbox` |

A backend that can't be started or reached makes the run `INCOMPLETE`, never `PASS`. Only the operator's environment sets the backend; nothing in the checkout can.

By default Coldverify is stricter than ColdStack's verify gate: a run is PASS only with a claim, proof for the change (see [typed claims](docs/fast-lane.md#docs-only-strict-merge-gate)), fresh steps, a real test count from JUnit XML that coldverify's test adapter signed, a verify recipe the change did not add, edit or delete (deleting every recipe is allowed) (see `docs/verify-trace.md`), no deleted test file or case, no added skip or xfail marker, no removed or changed assertion in a pre-existing test, and a PR `## Claim` that still matches the verified claim (`checks.tamper`, see `docs/verify-receipt.md`), and acceptance criteria that each have a covering proof test or observed flow (`checks.criteria`). An independent verifier writes those criteria from the claim and the base code only: `--builder-model MODEL` (repeat for each model that built the change) names the builders. When the run has a PR, the `Builder-Model: MODEL` lines anywhere in its description, `## Claim` included, must name the same models, or the criteria are INCOMPLETE before any model call; a `Builder-Model:` line alone never chooses a verifier, because the PR author writes it. For a regular strict run, the builder identity depends on whoever passes `--builder-model`. ColdStack's model router picks an `auditor/verifier` model from an independent family, and `codex exec` (read-only sandbox) or isolated Antigravity (`agy` in an empty directory with all tools denied) runs it once to derive the criteria and once, fresh, to link each one to the tests or flow observations that prove it. With the default route, a missing builder identity, `cold`, or the routed verifier CLI (`codex` or `agy`) leaves the criteria INCOMPLETE. Coldbox CI guests hold no model credential by design, so in a guest `checks.criteria` is always INCOMPLETE and points to the separate `coldverify criteria` check. That one result is the exception to the criteria rules above: it does not count toward a guest's verdict, and the verdict's reason then always contains `criteria not evaluated in a CI guest`, so a guest PASS never means criteria were covered (its shared evidence record stays `incomplete`, see `docs/evidence.md`). Outside a guest, criteria count as usual. Only a root-owned `/etc/coldbox/host` naming a listed host makes a guest; `COLDBOX_GUEST=0` can turn guest mode off but nothing in the environment can turn it on.

A trusted host (not a CI job) makes that check with `coldverify --criteria-check PR [--publish-check]`: it reads the PR description and commits from GitHub, looks up the repository and PR number in the database of T3 Code, the agent app that records which model built each PR, (`~/.t3/userdata/statev2.sqlite`, opened read-only), excludes the linked builder model, and returns INCOMPLETE before any model call if the record is missing, unreadable, or conflicting, takes the proof test names as untrusted input from the newest legacy GitHub Actions receipt comment, which must end with a `<!-- coldverify repro: {json} -->` block matching the PR's base, head and claim (at most 200, and each file must exist inside the head snapshot), derives and links the criteria the same way, prints the result JSON and, with `--publish-check`, posts it as a `coldverify criteria` check run on the head (success only for PASS). `--publish-check` is refused in GitHub Actions and Coldbox guests. The check is informational: nothing may require or gate on it until #79 gives it a publisher other workflows cannot imitate. The host criteria check ignores `Builder-Model:` lines, including inside the claim. Run it under the host account that can read T3 state. Builder identity relies on the PR links the builder or operator records in that T3 instance. It applies to the whole PR. Threads linked to the same PR must agree on the builder model.

`--bug-fix` selects bug-fix proof. Tests that pass on both sides are acceptance tests. Only an observed invariant under `Claim-Type: refactor` can prove a 0/0 replay. Identical non-zero exits are unchanged tests. A test that fails on base and passes on head runs once more in a second checkout of the same base, prepared the same way; if it does not fail there again it is `flaky` and never proof, and without a proof the repro is FAIL. A strict Python 1/0 test is proof only when its replay process runs a changed non-test line inside a function, bound to the pinned head file and reported under a per-run signature (`docs/verify-trace.md`); otherwise it is `unproven`. If a new feature's test fails on base because it reads a name the head adds (base exit 3) and passes on head while running a changed line, it is `missing-on-base` and counts as proof. The tests run even when the repro fails. Any assertion failure on head, lost base pass, or unresolved base assertion failure makes the repro FAIL. Classifications appear in output and evidence. Steps are never reused unless `--cache` is given, and `--no-cache` overrides `--cache`. With `--cache`, a `normal`-risk change reuses the test run of a trusted PASS receipt (a Coldbox App `coldverify receipt` check run) only when its tree, recipe and environment hashes all match, and the receipt says `reused from <check run URL>`; a `high`-risk change always runs the suite fresh. Inside GitHub Actions or a Coldbox guest, strict `--cache` is refused (INCOMPLETE) because the CI suite must run fresh. Each strict run also appends a line to the clone's receipt archive, and `coldverify --history` shows which proof strategy produced which verdict for which change type (`docs/verify-receipt.md#archive`). The receipt's `suggestion` names the newest earlier PASS for the same paths and whether this run used its proofs; it never changes the verdict.

Strict Python bug-fix replay also checks for hardcoded answers and tests that newly mock the call
they assert. It returns INCOMPLETE when the committed code fits one of these patterns. See the
[fake-fix benchmark](docs/fake-fix-benchmark.md) for examples, limits and the paired timing results.

Vitest repro uses the package's prepared `node_modules` in the checkout where Coldverify runs. Run the repository's setup before Coldverify. Base and head must have the same dependencies. Strict proof uses a prepared `@vitest/coverage-v8` or `@vitest/coverage-istanbul` provider to check that the selected test runs a changed production line beyond what the test file runs during collection.

A trusted host signs receipts assembled from Coldbox VM observations. The
Coldbox App publisher verifies the signature and live PR inputs before it
creates the `coldbox verify (signed receipt)` check. `coldverify --require-receipt`
requires that check and the current signed PR inputs. See the
[host signing and publishing commands](docs/verify-receipt.md#sign-verify-and-publish-on-the-host).

`coldverify --deployed URL_OR_HOST` verifies a live deployment instead of a change: it runs the project's flows that read `COLD_DEPLOYED_TARGET` once against that target and writes the same receipt, with no repro or tests. The flows must only read from the target (see `docs/verify-receipt.md`).

In a GitHub Actions job, a strict `--ci` run is the merge gate: it exits 1 when the test suite is missing, fails, or is incomplete, declared flows fail or could not run, the secret scan or lesson checks find something (`docs/fast-lane.md`), or a bug fix has no test that fails on base and passes on head (what `--compat` accepts; a proof that runs no changed line still counts here, while the receipt says `INCOMPLETE`) and no `--no-repro-reason`: it then says "this PR is marked as a fix; add a test that fails without your change and passes with it". A PR is a bug fix when its title or branch starts with `fix` (`fix:`, `fix/`, `fix-`, `fix_` or the word), or its description has a line `Bug fix: yes` or `Type: bug`, or says it fixes a bug or fixed the bug; labels do not count. PRs with an explicit code `Claim-Type:` return the strict receipt verdict. On push to main without a PR claim, the merge gate checks the full suite and declared flows, and the receipt reports `INCOMPLETE`.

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
standalone criteria check. The separate PR criteria service uses ColdStack's model router with `codex exec` or isolated Antigravity (`agy`), and high-risk sign-off uses `codex exec`, as described above.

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
python3 -m pip install --no-compile -r requirements.txt
python3 scripts/run_tests.py
```

`scripts/run_tests.py` runs every test under `tests/` in its own process, one per CPU (`--jobs N` to change). CI runs the suite through `.fleet/verify.sh`, which calls this runner, inside one strict coldverify run; each test writes JUnit XML signed by coldverify's test adapter. It fails if no test is found, if any test fails, or if a discovered test neither ran nor was skipped by its class or module fixture (which `unittest discover` also accepts). Tests that check wall-clock time carry `@run_alone` from `tests/run_alone.py` and run one at a time after the rest, so the other tests cannot slow them down. It prints the slowest tests. `cd tests && python3 -m unittest discover -p "test*.py"` still runs the suite serially.

## Compare receipts

`coldverify diff` compares two runs. It works offline, writes nothing, runs no
tests and verifies nothing.

```sh
coldverify diff old-receipt.json .cold/verify-receipt.json
coldverify diff --repo . --json --fail-on-regression
```

The first form compares two receipts: the verdict, checks, repro result, repro
tests, flows, recipe steps with their command changes and durations, and the
commit, tree, recipe and environment hashes. With `--repo`, or with no
arguments, it compares the two newest runs in the
[archive](docs/verify-receipt.md#archive). The archive keeps each run's verdict
and proofs but no checks, steps or durations, so compare receipts for those.

A run regressed if its verdict, or anything listed in both runs, got worse:
`PASS` to `INCOMPLETE` or `FAIL`, or `INCOMPLETE` to `FAIL`. A failure that only
the head run lists also counts. Something only the base run lists is reported as
`removed`, which is not a regression. A change is an improvement only if the
head run passes, so `FAIL` to `INCOMPLETE` is neither. A step that becomes
`skip` is not a regression by itself, because cached steps are also recorded as
`skip`. It can still make the `tests` check and the verdict `INCOMPLETE`.

`--json` prints one object with `schema_version: 1`, `verdict`, `regressed`,
`regressions`, `summary`, `metadata` and `entries`. Names are matched exactly,
then known secrets are hidden in the output. Because a path can contain spaces,
the rest of a name is hidden from its first absolute, home (`~`), Windows or
`file:` path on, or after an earlier secret. This can also hide a relative path
attached to a flag, such as `-Isrc/include`.

| Exit | Meaning |
| --- | --- |
| 0 | The runs were compared. There may be regressions unless you use `--fail-on-regression`. |
| 1 | `--fail-on-regression` found a regression. |
| 2 | The arguments are invalid, there are fewer than two archived runs, or a receipt or the archive is missing, unsafe or corrupt. |

Receipts must be regular files of at most 4 MiB. A link must be relative and
stay inside the folder that holds it, as `.cold/verify-receipt.json` does.

The `verify_diff` MCP tool takes `repo`, and `base_receipt` and `head_receipt`
together or not at all. Both paths are relative to the repository root and must
stay inside it. A regression is a normal result, so read `regressed`. Long lists
are cut to fit one reply and marked `truncated`. The `verdict`, `regressed` and
`summary` fields always cover the full comparison.

## Limitations

- Linux and macOS only, Python 3.12 or newer. Windows and WSL are refused.
- A strict PASS needs evidence that covers the claim. Changes without a qualifying proof test or observed flow are FAIL or INCOMPLETE.
- Acceptance criteria need ColdStack's model router (`cold`) and the Codex (`codex`) or Antigravity (`agy`) CLI, or a trusted standalone adapter.
- The recipe runs as the same user as the verifier, so a hostile change can tamper with the verifier's outputs. Run it on code you are willing to execute, ideally in a disposable VM or container backend.
- Remote backends (`ssh:`, `container:`, `coldbox`) need those tools installed and reachable; a backend that cannot start makes the run INCOMPLETE, never PASS.
