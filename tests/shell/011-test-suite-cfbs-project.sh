#!/bin/bash

set -e
set -x

tmpdir=$(mktemp -d)
output_file=$(mktemp)
trap "rm -rf $tmpdir $output_file" EXIT

# A cfbs project with masterfiles and a local module using the stdlib (m()).
# The test calls the module's bundle, then asserts on the result.
cp -r tests/shell/fixtures/011-test-suite-cfbs-project/. "$tmpdir/"
cd "$tmpdir"
# </dev/null: init and add still prompt, closed stdin takes the defaults
cfengine init --non-interactive </dev/null
cfengine add ./app_module/ </dev/null

if cfengine test >"$output_file" 2>&1; then
	cat "$output_file"
	echo "FAIL: expected the cfbs-project suite to fail (it has a deliberately-failing assertion)"
	exit 1
fi
cat "$output_file"

grep -qF "cfengine test: 1 passed, 1 failed, 0 errors" "$output_file"
grep -qF "tests/test_app_config.cf::test_app_config" "$output_file"
grep -qF "FAIL   tests/test_app_config.cf::test_app_config::app config file is world-writable (should fail)  ->  /tmp/cfengine_test_suite_app.conf has permissions 644, expected 777" "$output_file"

# --- --test-only: same result, with the standard library loaded by the
# generated policy instead of the project's promises.cf ---
if cfengine test --test-only >"$output_file" 2>&1; then
	cat "$output_file"
	echo "FAIL: expected the cfbs-project suite to fail with --test-only too"
	exit 1
fi
cat "$output_file"
grep -qF "cfengine test: 1 passed, 1 failed, 0 errors" "$output_file"
