#!/bin/bash

set -e
set -x

tmpdir=$(mktemp -d)
output_file=$(mktemp)
trap "rm -rf $tmpdir $output_file" EXIT

cp -r tests/shell/fixtures/012-test-full-policy/. "$tmpdir/"
cd "$tmpdir"

# A cfbs project whose module's bundle is in the bundlesequence.
# </dev/null: init and add still prompt, closed stdin takes the defaults
cfengine init --non-interactive </dev/null
cfengine add ./real_policy/ </dev/null

# The bundle writes a file using a variable only the test fixtures set. By
# default it runs per test with that test's fixture; with --test-only it only
# runs once during setup, without any fixture.

# --- Default: the real bundle converges fresh per test file, using that
# test's own fixture, so both pass. ---
if ! cfengine test >"$output_file" 2>&1; then
	cat "$output_file"
	echo "FAIL: expected the suite to pass by default (full policy run)"
	exit 1
fi
cat "$output_file"
grep -qF "cfengine test: 2 passed, 0 failed, 0 errors" "$output_file"

# --- With --test-only: the real bundle only ran once, with no per-test
# fixture in scope, so neither test's expected content matches. ---
if cfengine test --test-only >"$output_file" 2>&1; then
	cat "$output_file"
	echo "FAIL: expected the suite to fail with --test-only"
	exit 1
fi
cat "$output_file"
grep -qF "cfengine test: 0 passed, 2 failed, 0 errors" "$output_file"
