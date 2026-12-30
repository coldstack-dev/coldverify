#!/usr/bin/env bash
set -euo pipefail

usage='usage: two-commit-demo.sh NEW_DIRECTORY [--prove]'
prove=${2-}
if [[ -z ${1-} || $1 == -* || ( -n $prove && $prove != --prove ) ]]; then
  printf '%s\n' "$usage" >&2
  exit 2
fi
coldverify=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)/coldverify

add_regression_test() {
  printf 'import unittest\nfrom calc import add\n\nclass Add(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n' > tests/test_calc.py
}

python3 "$coldverify" --version > /dev/null
git --version > /dev/null
mkdir "$1"
cd "$1"
git init -q -b main
git config user.name 'Coldverify demo'
git config user.email 'demo@localhost'
mkdir tests .fleet
printf '/.worktrees/\n/.cold/\n' > .gitignore
printf 'def add(a, b):\n    return a - b\n' > calc.py
printf 'import unittest\n\nclass Other(unittest.TestCase):\n    def test_zero(self):\n        self.assertEqual(0, 0)\n' > tests/test_other.py
printf 'set -eu\npython3 "$COLD_VERIFY_UNITTEST" discover -s tests -v\n' > .fleet/verify.sh
if [ -n "$prove" ]; then
  add_regression_test
  git add .
  git commit -qm 'Add a calculator and a test that shows its bug'
else
  python3 "$coldverify" init
  git add .
  git commit -qm 'Add the starter workflow and calculator'
fi
git update-ref refs/remotes/origin/main HEAD
git switch -qc fix/add
printf 'def add(a, b):\n    return a + b\n' > calc.py
[ -n "$prove" ] || add_regression_test
git add .
git commit -qm 'Fix addition'
if [ -n "$prove" ]; then
  printf 'Run:\n  cd %q\n  python3 %q prove main..HEAD --require-repro\n' "$PWD" "$coldverify"
  printf '%s\n' 'Expected: PROVEN, exit 0. test_add fails on main and passes on fix/add.'
else
  printf 'Run:\n  cd %q\n  python3 %q --ci --claim "add(2, 3) returns 5"\n' "$PWD" "$coldverify"
  printf '%s\n' 'Expected: repro PASS (test_add exits: base 1, head 0) and tests PASS.' \
    'The receipt is INCOMPLETE, exit 2. Criteria need two things that this demo does not have:' \
    '  --builder-model for each model that really built the change' \
    '  a criteria verifier independent of all of them' \
    'A script wrote this change, so do not make up a model name. Use both on your own change.'
fi
