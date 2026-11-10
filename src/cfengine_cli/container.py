import hashlib
import os
import re
import shutil
import subprocess
import tempfile

from cfengine_cli import paths
from cfengine_cli.report import RunResults, run_and_parse, print_report
from cfengine_cli.utils import UserError

_DOCKERFILE_DIR = os.path.join(os.path.dirname(__file__), "docker", "test-agent")
_IMAGE_TAG = "cfengine-cli-test-agent:latest"
_ASSERT_DECLARATION = "/var/cfengine/modules/promises/promise_agent.cf"
_STDLIB = "/var/cfengine/inputs/lib/stdlib.cf"
_PROJECT_MOUNT = "/mnt/project"
_BUNDLE_AGENT_DECLARATION_RE = re.compile(r"bundle\s+agent\s+(\w+)")
_ASSERT_SECTION_RE = re.compile(r"^\s*assert\s*:", re.MULTILINE)


def assert_module_declaration_path() -> str:
    """Path to the `promise agent assert {...}` declaration
    so calling lint on files containing the assert-promise-type will pass"""
    return os.path.join(_DOCKERFILE_DIR, "assert-module", "promise_agent.cf")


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


def _read_file(path: str) -> str:
    with open(path) as file:
        return file.read()


def _bundle_bodies_declared_in(content: str) -> list:
    """[(name, body), ...] for every `bundle agent <name> { ... }` in
    content, in order, body being the brace-matched text between (and
    including) its own braces."""
    bodies = []
    for match in _BUNDLE_AGENT_DECLARATION_RE.finditer(content):
        name = match.group(1)
        start = content.index("{", match.end())
        depth = 0
        end = start
        for end in range(start, len(content)):
            if content[end] == "{":
                depth += 1
            elif content[end] == "}":
                depth -= 1
                if depth == 0:
                    break
        bodies.append((name, content[start : end + 1]))
    return bodies


def _bundle_names_declared_in(path: str) -> list:
    """Test (reportable) bundles in a file, in order -- a bundle only counts
    as a test if it has its own `assert:` section. A bundle with no
    `assert:` section (e.g. a shared bundle computing some vars) is just
    available to be called via `methods:` from a test bundle, like any other
    bundle in this file's inputs, without being reported as a test of its
    own."""
    names = [
        name
        for name, body in _bundle_bodies_declared_in(_read_file(path))
        if _ASSERT_SECTION_RE.search(body)
    ]
    if not names:
        raise UserError(f"No bundle with an 'assert:' section found in {path}")
    return names


def _is_test_file(path: str) -> bool:
    name = os.path.basename(path)
    return name.startswith("test_") and name.endswith(".cf")


def discover_test_files(tests_dir: str = "tests") -> list:
    found = _expand_directories([tests_dir]) if os.path.isdir(tests_dir) else []
    return found or sorted(
        os.path.join(".", f) for f in os.listdir(".") if _is_test_file(f)
    )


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


def _run_cf_content(test_mount: str, bundle_reports: list) -> str:
    """run.cf for one test file: the stdlib, the assert declaration and the
    test file as inputs, and each test bundle wrapped in START/DONE report
    bundles, so the output can be attributed to it."""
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
    inputs = ", ".join(f'"{i}"' for i in [_STDLIB, _ASSERT_DECLARATION, test_mount])
    sequence = ", ".join(f'"{name}"' for name in bundlesequence)
    return "\n".join(
        [
            "body common control",
            "{",
            f"  inputs => {{ {inputs} }};",
            f"  bundlesequence => {{ {sequence} }};",
            "}",
            "",
        ]
        + bundle_defs
    )


def run_files_in_container(
    files: list, dockerfile: str | None = None, rebuild: bool = False
) -> int:
    """Runs each test_*.cf file with cf-agent in its own container, started
    from the (already bootstrapped) test image, and prints a pytest-style
    report. Each test bundle in a file is its own "<file>::<bundle>" row.

    The current directory is mounted read-only at /mnt/project, so a test
    can load other project files relative to itself via
    $(this.promise_dirname) (see tests/shell/007-test-container.sh)."""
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

    report_ids = []
    results = RunResults(set(), {}, [])
    for test_file in test_files:
        rel_path = os.path.relpath(test_file, project_dir)
        file_report_id = rel_path.replace(" ", "_")
        bundle_reports = [
            (name, f"{file_report_id}::{name}") for name in bundles[test_file]
        ]
        test_names = [report_id for _, report_id in bundle_reports]
        report_ids += test_names

        with tempfile.TemporaryDirectory(prefix="cfengine-test-") as runner_dir:
            test_mount = f"{_PROJECT_MOUNT}/{rel_path}"
            with open(os.path.join(runner_dir, "run.cf"), "w") as run_cf:
                run_cf.write(_run_cf_content(test_mount, bundle_reports))
            mount_args = [
                "-v",
                f"{project_dir}:{_PROJECT_MOUNT}:ro",
                "-v",
                f"{runner_dir}:/mnt/runner:ro",
            ]
            # Validate first: on invalid policy cf-agent would run failsafe,
            # which on a bootstrapped host starts the daemons and never exits
            run_command = (
                f"{paths.bin('cf-promises')} -f /mnt/runner/run.cf && "
                f"{paths.bin('cf-agent')} -KIf /mnt/runner/run.cf"
            )
            one = run_and_parse(mount_args, run_command, test_names, image=image_tag)

        results.completed.update(one.completed)
        results.marks_by_test.update(one.marks_by_test)
        results.failures.extend(one.failures)

    return print_report(report_ids, results)
