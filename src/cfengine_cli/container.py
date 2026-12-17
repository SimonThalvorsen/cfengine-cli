import glob
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import uuid
from typing import NamedTuple

from cfbs.commands import build_command
from cfbs.utils import is_cfbs_repo, merge_json, read_json

from cfengine_cli import paths
from cfengine_cli.report import (
    RunResults,
    run_and_parse,
    print_report,
    run_and_scan_asserts,
    print_assert_totals,
)
from cfengine_cli.lint import _parse_policy_file
from cfengine_cli.utils import UserError

_DOCKERFILE_DIR = os.path.join(os.path.dirname(__file__), "docker", "test-agent")
_IMAGE_TAG = "cfengine-cli-test-agent:latest"
_ASSERT_DECLARATION = "/var/cfengine/modules/promises/promise_agent.cf"
_STDLIB = "/var/cfengine/inputs/lib/stdlib.cf"
_PROJECT_MOUNT = "/mnt/project"
_PROJECT_DIR = "/mnt/project-copy"


def assert_module_declaration_path() -> str:
    """Path to the `promise agent assert {...}` declaration
    so calling lint on files containing the assert-promise-type will pass"""
    return os.path.join(_DOCKERFILE_DIR, "assert-module", "promise_agent.cf")


def init_dockerfile(target_dir: str = ".") -> int:
    """Copies the built-in Dockerfile (and the assert-module/ it COPYs) into
    target_dir, as a starting point for --dockerfile."""
    files = ["Dockerfile", os.path.join("assert-module", "promise_agent.cf")]
    existing = [f for f in files if os.path.exists(os.path.join(target_dir, f))]
    if existing:
        raise UserError(f"Not overwriting existing {', '.join(existing)}")
    for f in files:
        os.makedirs(os.path.dirname(os.path.join(target_dir, f)), exist_ok=True)
        shutil.copy(os.path.join(_DOCKERFILE_DIR, f), os.path.join(target_dir, f))
    print("Created Dockerfile -- edit FROM, then: cfengine test --dockerfile .")
    return 0


def require_docker() -> None:
    if shutil.which("docker") is None:
        raise UserError(
            "`cfengine test` runs the tests inside a Docker container -- install Docker to use it."
        )


def _resolve_dockerfile(dockerfile: str | None) -> tuple:
    """--dockerfile may point at a Dockerfile itself or at the directory
    containing one; returns (build_context_dir, dockerfile_path).
    None => use the built-in Dockerfile."""
    if dockerfile is None:
        return _DOCKERFILE_DIR, os.path.join(_DOCKERFILE_DIR, "Dockerfile")
    abs_path = os.path.abspath(dockerfile)
    if os.path.isfile(abs_path):
        return os.path.dirname(abs_path), abs_path
    return abs_path, os.path.join(abs_path, "Dockerfile")


def _image_tag_for(dockerfile_path: str) -> str:
    """The built-in Dockerfile keeps the stable tag; any other gets its own
    tag derived from its path, so they don't overwrite each other."""
    abs_path = os.path.abspath(dockerfile_path)
    if abs_path == os.path.abspath(os.path.join(_DOCKERFILE_DIR, "Dockerfile")):
        return _IMAGE_TAG
    digest = hashlib.sha256(abs_path.encode()).hexdigest()[:12]
    return f"cfengine-cli-test-agent-custom-{digest}:latest"


def _ensure_image_built(
    context_dir: str, dockerfile_path: str, image_tag: str, rebuild: bool
) -> None:
    cmd = ["docker", "build", "-q", "-t", image_tag, "-f", dockerfile_path]
    if rebuild:
        cmd.append("--no-cache")
    cmd.append(context_dir)
    result = subprocess.run(cmd)
    if result.returncode != 0:
        raise UserError("Failed to build the cfengine-test Docker image.")


def _docker_cleanup(*args: str) -> None:
    """Best-effort `docker <args>` for rm/rmi cleanup."""
    subprocess.run(["docker", *args], capture_output=True)


def _run_setup_and_commit(
    mount_args: list, setup_commands: list, image_tag: str
) -> str:
    """Runs setup_commands once in a throwaway container and commits the
    result to an image, so every test starts pre-set-up."""
    container_name = f"cfengine-cli-test-prep-{uuid.uuid4().hex[:12]}"
    prepped_tag = f"cfengine-cli-test-agent-prepped:{uuid.uuid4().hex[:12]}"
    try:
        setup = subprocess.run(
            [
                "docker",
                "run",
                "--name",
                container_name,
                *mount_args,
                image_tag,
                "sh",
                "-c",
                " && ".join(setup_commands),
            ]
        )
        if setup.returncode != 0:
            raise UserError(
                "Failed to set up the test environment -- see output above."
            )
        commit = subprocess.run(
            ["docker", "commit", container_name, prepped_tag],
            capture_output=True,
            text=True,
        )
        if commit.returncode != 0:
            raise UserError(
                f"Failed to commit the prepared test container: {commit.stderr.strip()}"
            )
    finally:
        # Also on Ctrl-C, which doesn't stop the container by itself
        _docker_cleanup("rm", "-f", container_name)
    return prepped_tag


def prepare_test_masterfiles(masterfiles: str | None = None) -> tuple:
    """(rc, masterfiles_dir) for `cfengine test`: a cfbs project is built and
    tested against its own out/masterfiles; outside one, --masterfiles names
    a built masterfiles directory to use instead; otherwise None."""
    if is_cfbs_repo():
        if masterfiles is not None:
            raise UserError(
                "--masterfiles is for tests outside a cfbs project -- a cfbs "
                "project is tested against its own build (out/masterfiles)."
            )
        return build_command(), "out/masterfiles"
    if masterfiles is None:
        return 0, None
    if not os.path.isfile(os.path.join(masterfiles, "promises.cf")):
        raise UserError(
            f"--masterfiles '{masterfiles}' has no promises.cf -- point it at a "
            "built masterfiles directory, e.g. out/masterfiles from `cfbs build`."
        )
    return 0, masterfiles


def _has_promises_cf(masterfiles_dir: str | None) -> bool:
    """False for a cfbs project built without the masterfiles module."""
    return masterfiles_dir is not None and os.path.isfile(
        os.path.join(masterfiles_dir, "promises.cf")
    )


class ProjectSetup(NamedTuple):
    mount_args: list
    setup_commands: list
    init_mount: str | None  # the project's services/init.cf, if any
    declares_assert: bool  # whether that declares the assert promise type


def _project_setup(
    masterfiles_dir: str, run_policy_in_setup: bool = True
) -> ProjectSetup:
    """Commands that deploy a built masterfiles directory in the container
    and do what a host's first agent run does: bootstrap, update.cf, then
    (if run_policy_in_setup) promises.cf once."""
    abs_masterfiles = os.path.abspath(masterfiles_dir)
    cf_agent = paths.bin("cf-agent")
    # The built files may be group-writable, which cf-agent refuses
    copy = "(umask 022 && cp -r /mnt/project_masterfiles{} {})"
    if _has_promises_cf(masterfiles_dir):
        setup_commands = [
            "rm -rf /var/cfengine/inputs /var/cfengine/masterfiles",
            copy.format("", "/var/cfengine/masterfiles"),
            f"{cf_agent} --bootstrap 127.0.0.1 "
            "--skip-bootstrap-service-start --skip-bootstrap-policy-run",
            # update.cf fetches from this host's cf-serverd, which is already
            # listening when the command returns
            paths.bin("cf-serverd"),
            # cf-execd would schedule policy runs of its own during setup
            f"{cf_agent} -KIf /var/cfengine/inputs/update.cf "
            "-D persistent_disable_cf_execd",
        ]
        if run_policy_in_setup:
            setup_commands.append(f"{cf_agent} -KIf /var/cfengine/inputs/promises.cf")
    else:
        # No masterfiles module: keep the image's own policy (and stdlib),
        # just add the project's files on top
        setup_commands = [copy.format("/.", "/var/cfengine/masterfiles/")]
    if os.path.isdir(os.path.join(abs_masterfiles, "modules")):
        setup_commands.append(copy.format("/modules/.", "/var/cfengine/modules/"))

    init_mount = None
    declares_assert = False
    project_init_file = os.path.join(abs_masterfiles, "services", "init.cf")
    if os.path.isfile(project_init_file):
        init_mount = "/var/cfengine/masterfiles/services/init.cf"
        declares_assert = "assert" in _declared_promise_types(project_init_file)

    return ProjectSetup(
        mount_args=["-v", f"{abs_masterfiles}:/mnt/project_masterfiles:ro"],
        setup_commands=setup_commands,
        init_mount=init_mount,
        declares_assert=declares_assert,
    )


def _node_text(node) -> str:
    return node.text.decode()


def _file_control_namespace(body_block) -> str | None:
    """The namespace a `body file control` block sets, if any."""
    kinds = {child.type: _node_text(child) for child in body_block.children}
    if (kinds.get("body_block_type"), kinds.get("body_block_name")) != (
        "file",
        "control",
    ):
        return None
    for body in body_block.children:
        if body.type != "body_block_body":
            continue
        for attribute in body.children:
            if attribute.type != "attribute":
                continue
            name, *rest = attribute.children
            if _node_text(name) == "namespace" and rest:
                return _node_text(rest[-1]).strip("\"'")
    return None


def _has_assert_section(bundle_block) -> bool:
    for body in bundle_block.children:
        if body.type != "bundle_block_body":
            continue
        for section in body.children:
            if section.type != "bundle_section":
                continue
            guard = section.children[0] if section.children else None
            if guard is not None and guard.type == "promise_guard":
                if _node_text(guard).rstrip(":").strip() == "assert":
                    return True
    return False


def _bundle_names_declared_in(path: str) -> list:
    """Test bundles in a file, in order: agent bundles with their own
    `assert:` section. Other bundles can still be called via `methods:`.
    A bundle after a `body file control` namespace is returned namespaced
    (`ns:name`), as the bundlesequence needs it."""
    tree, _, _ = _parse_policy_file(path)
    if tree.root_node.has_error:
        raise UserError(f"Could not parse {path} -- check it with `cfengine lint`")

    names = []
    namespace = "default"
    for node in tree.root_node.children:
        if node.type == "body_block":
            namespace = _file_control_namespace(node) or namespace
            continue
        if node.type != "bundle_block":
            continue
        kinds = {child.type: child for child in node.children}
        if _node_text(kinds["bundle_block_type"]) != "agent":
            continue
        if not _has_assert_section(node):
            continue
        name = _node_text(kinds["bundle_block_name"])
        if "parameter_list" in kinds:
            raise UserError(
                f"Test bundle '{name}' in {path} takes parameters -- a bundle "
                "with an assert: section is run directly, so it can't take "
                "any. Call it from a bundle without parameters via methods:."
            )
        names.append(name if namespace == "default" else f"{namespace}:{name}")

    if not names:
        raise UserError(f"No bundle with an 'assert:' section found in {path}")
    return names


def _declared_promise_types(cf_file_path: str) -> set:
    """Names of the `promise agent <name>` blocks in a file."""
    tree, _, _ = _parse_policy_file(cf_file_path)
    names = set()
    for node in tree.root_node.children:
        if node.type != "promise_block":
            continue
        kinds = {child.type: child for child in node.children}
        if _node_text(kinds["promise_block_type"]) == "agent":
            names.add(_node_text(kinds["promise_block_name"]))
    return names


def _is_test_file(path: str) -> bool:
    name = os.path.basename(path)
    return name.startswith("test_") and name.endswith(".cf")


def discover_test_files(tests_dir: str = "tests") -> list:
    found = _expand_directories([tests_dir]) if os.path.isdir(tests_dir) else []
    return found or sorted(
        os.path.join(".", f) for f in os.listdir(".") if _is_test_file(f)
    )


def discover_module_files() -> list:
    """Module policy (`<module>/main.cf`), loaded in every test."""
    return sorted(glob.glob("*/main.cf"))


def _fixture_for(test_file: str) -> str | None:
    """tests/fixtures/test_x.json for tests/test_x.cf, if it exists."""
    stem = os.path.splitext(os.path.basename(test_file))[0]
    fixture = os.path.join(os.path.dirname(test_file), "fixtures", f"{stem}.json")
    return fixture if os.path.isfile(fixture) else None


def _expand_directories(paths: list) -> list:
    """Files are kept as given; directories are walked for test_*.cf files,
    skipping hidden directories."""
    expanded = []
    for path in paths:
        if not os.path.isdir(path):
            expanded.append(path)
            continue
        for root, dirs, files in os.walk(path):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            expanded += sorted(os.path.join(root, f) for f in files if _is_test_file(f))
    return expanded


def _marker_bundles(bundle_reports: list) -> tuple:
    """(bundlesequence, bundle definitions): each test bundle wrapped in
    START/DONE report bundles, so the output can be attributed to it."""
    bundlesequence = []
    bundle_defs = []
    for i, (bundle_name, report_id) in enumerate(bundle_reports):
        start, done = f"cftest_start_{i}", f"cftest_done_{i}"
        bundlesequence += [start, bundle_name, done]
        bundle_defs += [
            f"bundle agent {start}",
            "{",
            "  reports:",
            f'    "[CFTEST-START] {report_id}";',
            "}",
            "",
            f"bundle agent {done}",
            "{",
            "  reports:",
            f'    "[CFTEST-DONE] {report_id}";',
            "}",
            "",
        ]
    return bundlesequence, "\n".join(bundle_defs)


def _run_cf_content(inputs: list, bundle_reports: list) -> str:
    """run.cf for one test file: the given inputs and the test bundles, with
    their START/DONE markers."""
    bundlesequence, bundle_defs = _marker_bundles(bundle_reports)
    inputs_str = ", ".join(f'"{i}"' for i in inputs)
    sequence = ", ".join(f'"{name}"' for name in bundlesequence)
    return "\n".join(
        [
            "body common control",
            "{",
            f"  inputs => {{ {inputs_str} }};",
            f"  bundlesequence => {{ {sequence} }};",
            "}",
            "",
            bundle_defs,
        ]
    )


def _merge_def_json(
    masterfiles_dir: str, fixture: str | None, inputs: list, bundlesequence: list
) -> str:
    """The project's def.json, with the fixture merged in the way `cfbs
    build` merges def.json (objects merge, lists append), plus the test's
    inputs and bundles at the end of the bundlesequence."""
    merged = read_json(os.path.join(masterfiles_dir, "def.json")) or {}
    if fixture is not None:
        merged = merge_json(merged, read_json(fixture) or {})
    extra = {
        "inputs": inputs,
        "vars": {"control_common_bundlesequence_end": bundlesequence},
    }
    return json.dumps(merge_json(merged, extra), indent=2)


def _write_policy(path: str, content: str) -> None:
    """cf-agent refuses policy files writable by group or others, which is
    what a host umask like 002 gives."""
    with open(path, "w") as policy_file:
        policy_file.write(content)
    os.chmod(path, 0o600)


def run_in_container(
    masterfiles_dir: str, dockerfile: str | None = None, rebuild: bool = False
) -> int:
    """For a project without test_*.cf files: runs its promises.cf once and
    reports any [ASSERT] lines it prints, otherwise cf-agent's exit code."""
    if not _has_promises_cf(masterfiles_dir):
        raise UserError(
            f"Nothing to run -- '{masterfiles_dir}' has no promises.cf and "
            "there are no test_*.cf files."
        )
    require_docker()
    context_dir, dockerfile_path = _resolve_dockerfile(dockerfile)
    image_tag = _image_tag_for(dockerfile_path)
    _ensure_image_built(context_dir, dockerfile_path, image_tag, rebuild)

    project = _project_setup(masterfiles_dir, run_policy_in_setup=False)
    prepped_image = _run_setup_and_commit(
        project.mount_args, project.setup_commands, image_tag
    )
    promises = "/var/cfengine/masterfiles/promises.cf"
    try:
        results = run_and_scan_asserts(
            [
                "docker",
                "run",
                "--rm",
                prepped_image,
                "sh",
                "-c",
                f"{paths.bin('cf-promises')} -f {promises} && "
                f"{paths.bin('cf-agent')} -KIf {promises}",
            ]
        )
    finally:
        _docker_cleanup("rmi", prepped_image)

    # A failing assert alone doesn't make cf-agent exit non-zero, so a
    # non-zero exit means the run itself broke
    if results.passed == results.failed == results.errors == 0:
        if results.returncode != 0:
            print(f"cf-agent exited with code {results.returncode} -- see above")
        return results.returncode
    errors = results.errors + (1 if results.returncode != 0 else 0)
    rc = print_assert_totals(results.passed, results.failed, errors)
    return results.returncode or rc


def run_files_in_container(
    files: list,
    masterfiles_dir: str | None = None,
    dockerfile: str | None = None,
    rebuild: bool = False,
    test_only: bool = False,
) -> int:
    """Runs each test_*.cf file with cf-agent in its own container, started
    from the (already bootstrapped) test image, and prints a pytest-style
    report. Each test bundle in a file is its own "<file>::<bundle>" row.

    The current directory is mounted read-only and copied inside
    the container, so a test can load other project files relative to itself via
    $(this.promise_dirname) (see tests/shell/007-test-container.sh).
    Module files (`*/main.cf`) are loaded in every test, and a
    tests/fixtures/test_x.json is used as test_x.cf's def.json.

    masterfiles_dir (a cfbs project's build, or --masterfiles) is deployed
    once in a shared setup step. If it has a promises.cf, each test runs at
    the end of it (added via def.json, with the test's fixture), so it sees
    the state a full agent run leaves behind. test_only instead runs
    promises.cf once during setup, without fixtures, and then just the test
    bundles."""
    require_docker()
    test_files = [os.path.abspath(f) for f in _expand_directories(files)]
    test_files = list(dict.fromkeys(f for f in test_files if _is_test_file(f)))
    if not test_files:
        raise UserError(
            "No test_*.cf files given to `cfengine test` -- nothing to run. "
            "Pass at least one file whose name starts with 'test_', "
            "e.g. `cfengine test tests/test_foo.cf`."
        )
    project_dir = os.getcwd()
    for test_file in test_files:
        if os.path.relpath(test_file, project_dir).startswith(".."):
            raise UserError(
                f"{test_file} is outside the current directory -- run "
                "`cfengine test` from a directory containing the tests."
            )

    # Resolve every file's bundles first, so a bad file fails before any run
    bundles = {f: _bundle_names_declared_in(f) for f in test_files}

    context_dir, dockerfile_path = _resolve_dockerfile(dockerfile)
    image_tag = _image_tag_for(dockerfile_path)
    _ensure_image_built(context_dir, dockerfile_path, image_tag, rebuild)
    check = ["docker", "run", "--rm", image_tag, "test", "-f", _ASSERT_DECLARATION]
    if dockerfile and subprocess.run(check).returncode:
        raise UserError(
            f"{dockerfile} lacks CFEngine/the assert module -- base it on the built-in one."
        )

    base_inputs = [_ASSERT_DECLARATION]
    if masterfiles_dir is None:
        return _run_tests(bundles, project_dir, base_inputs, image_tag)

    full_policy = _has_promises_cf(masterfiles_dir) and not test_only
    project = _project_setup(masterfiles_dir, run_policy_in_setup=not full_policy)
    if project.declares_assert:
        base_inputs.remove(_ASSERT_DECLARATION)
    if project.init_mount is not None:
        base_inputs.append(project.init_mount)
    prepped_image = _run_setup_and_commit(
        project.mount_args, project.setup_commands, image_tag
    )
    try:
        return _run_tests(
            bundles,
            project_dir,
            base_inputs,
            prepped_image,
            full_policy_masterfiles=masterfiles_dir if full_policy else None,
        )
    finally:
        _docker_cleanup("rmi", prepped_image)


def _run_tests(
    bundles: dict,
    project_dir: str,
    base_inputs: list,
    image_tag: str,
    full_policy_masterfiles: str | None = None,
) -> int:
    """bundles: {test file: names of its test bundles}. base_inputs are
    loaded before the module files and the test itself.
    full_policy_masterfiles: run each test at the end of that promises.cf
    instead of from a generated run.cf."""
    module_mounts = [f"{_PROJECT_DIR}/{m}" for m in discover_module_files()]
    report_ids = []
    results = RunResults(set(), {}, [])
    for test_file, bundle_names in bundles.items():
        rel_path = os.path.relpath(test_file, project_dir)
        file_report_id = rel_path.replace(" ", "_")
        bundle_reports = [(name, f"{file_report_id}::{name}") for name in bundle_names]
        test_names = [report_id for _, report_id in bundle_reports]
        report_ids += test_names

        with tempfile.TemporaryDirectory(prefix="cfengine-test-") as runner_dir:
            test_mount = f"{_PROJECT_DIR}/{rel_path}"
            inputs = base_inputs + module_mounts + [test_mount]
            mount_args = [
                "-v",
                f"{project_dir}:{_PROJECT_MOUNT}:ro",
                "-v",
                f"{runner_dir}:/mnt/runner:ro",
            ]
            fixture = _fixture_for(test_file)
            # Augments are read from next to the entry file
            def_json = os.path.join(runner_dir, "def.json")
            if full_policy_masterfiles is not None:
                entry = "/var/cfengine/masterfiles/promises.cf"
                bundlesequence, bundle_defs = _marker_bundles(bundle_reports)
                _write_policy(os.path.join(runner_dir, "markers.cf"), bundle_defs)
                merged = _merge_def_json(
                    full_policy_masterfiles,
                    fixture,
                    inputs + ["/mnt/runner/markers.cf"],
                    bundlesequence,
                )
                with open(def_json, "w") as def_json_file:
                    def_json_file.write(merged)
                mount_args += [
                    "-v",
                    f"{def_json}:/var/cfengine/masterfiles/def.json:ro",
                ]
            else:
                entry = "/mnt/runner/run.cf"
                # promises.cf loads the stdlib itself, run.cf has to
                _write_policy(
                    os.path.join(runner_dir, "run.cf"),
                    _run_cf_content([_STDLIB] + inputs, bundle_reports),
                )
                if fixture is not None:
                    shutil.copyfile(fixture, def_json)
            # The project files may be group-writable too, so run on a
            # copy made with a strict umask. Same for the assert declaration,
            # as COPY in the Dockerfile keeps the host's file mode.
            # Validate first: on invalid policy cf-agent would run failsafe,
            # which on a bootstrapped host starts the daemons and never exits
            run_command = (
                f"(umask 022 && cp -r {_PROJECT_MOUNT} {_PROJECT_DIR}) && "
                f"chmod 600 {_ASSERT_DECLARATION} && "
                f"{paths.bin('cf-promises')} -f {entry} && "
                f"{paths.bin('cf-agent')} -KIf {entry}"
            )
            one = run_and_parse(mount_args, run_command, test_names, image=image_tag)

        results.completed.update(one.completed)
        results.marks_by_test.update(one.marks_by_test)
        results.failures.extend(one.failures)

    return print_report(report_ids, results)
