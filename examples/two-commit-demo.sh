#!/usr/bin/env bash
set -euo pipefail

mkdir "${1:?usage: two-commit-demo.sh NEW_DIRECTORY}"
cd "$1"
git init -q -b main
git config user.name 'Coldverify demo'
git config user.email 'demo@example.invalid'
mkdir tests .fleet
printf '/.worktrees/\n/.cold/\n' > .gitignore
printf 'def add(a, b):\n    return a - b\n' > calc.py
printf 'import unittest\n\nclass Other(unittest.TestCase):\n    def test_zero(self):\n        self.assertEqual(0, 0)\n' > tests/test_other.py
printf 'set -eu\npython3 "$COLD_VERIFY_UNITTEST" discover -s tests -v\n' > .fleet/verify.sh
coldverify init
git add .
git commit -qm 'Add the starter workflow and calculator'
git update-ref refs/remotes/origin/main HEAD
git switch -qc fix/add
printf 'def add(a, b):\n    return a + b\n' > calc.py
printf 'import unittest\nfrom calc import add\n\nclass Add(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n' > tests/test_calc.py
git add .
git commit -qm 'Fix addition'
printf '%s\n' 'Run coldverify --ci --claim "add(2, 3) returns 5" here. Expected test_add exits: base 1, head 0.'
