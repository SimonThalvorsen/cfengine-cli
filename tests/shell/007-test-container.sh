#!/bin/bash

set -e
set -x

# Setup: create a temp directory for test files
tmpdir=$(mktemp -d)
trap "rm -rf $tmpdir" EXIT

mkdir $tmpdir/test-module
cd $tmpdir/test-module

cfengine init --policy-module --with-input --non-interactive

# A test loading the module's policy and calling its bundle
mkdir tests
cat >tests/test_module.cf <<'CF'
bundle common test_module_inputs
{
  vars:
    "inputs" slist => { "$(this.promise_dirname)/../test-module/main.cf" };
}

body file control
{
  inputs => { @(test_module_inputs.inputs) };
}

bundle agent test_module
{
  methods:
    "test_module:main"
      classes => if_ok("module_ran");

  assert:
    module_ran::
      "the module's bundle ran"
        str => "yes",
        equals => "yes";
}
CF

cfengine test
