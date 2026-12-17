import json
import os

import pytest

import cfengine_cli.container as container
from cfengine_cli.report import DeployResults
from cfengine_cli.utils import UserError


@pytest.fixture
def no_real_docker(monkeypatch):
    """Stub out the docker checks and image build."""
    monkeypatch.setattr(container, "require_docker", lambda: None)
    monkeypatch.setattr(container, "_ensure_image_built", lambda *a, **k: None)


# ---------------------------------------------------------------------------
# require_docker
# ---------------------------------------------------------------------------


def test_require_docker_raises_when_missing(monkeypatch):
    monkeypatch.setattr(container.shutil, "which", lambda name: None)
    with pytest.raises(UserError):
        container.require_docker()


def test_require_docker_passes_when_present(monkeypatch):
    monkeypatch.setattr(container.shutil, "which", lambda name: "/usr/bin/docker")
    container.require_docker()  # doesn't raise


# ---------------------------------------------------------------------------
# _resolve_dockerfile_dir / _image_tag_for
# ---------------------------------------------------------------------------


def test_resolve_dockerfile_defaults_to_builtin():
    context_dir, dockerfile_path = container._resolve_dockerfile(None)
    assert context_dir == container._DOCKERFILE_DIR
    assert dockerfile_path == f"{container._DOCKERFILE_DIR}/Dockerfile"


def test_resolve_dockerfile_accepts_a_directory(tmp_path):
    assert container._resolve_dockerfile(str(tmp_path)) == (
        str(tmp_path),
        str(tmp_path / "Dockerfile"),
    )


def test_resolve_dockerfile_keeps_a_non_default_dockerfile_name(tmp_path):
    dockerfile = tmp_path / "Dockerfile.rhel"
    dockerfile.write_text("FROM rockylinux:9\n")
    assert container._resolve_dockerfile(str(dockerfile)) == (
        str(tmp_path),
        str(dockerfile),
    )


def test_image_tag_for_builtin_dockerfile_is_the_stable_tag():
    _, dockerfile_path = container._resolve_dockerfile(None)
    assert container._image_tag_for(dockerfile_path) == container._IMAGE_TAG


def test_image_tag_for_custom_dockerfile_is_distinct_and_deterministic(tmp_path):
    tag_a = container._image_tag_for(str(tmp_path / "Dockerfile"))
    tag_b = container._image_tag_for(str(tmp_path / "Dockerfile"))
    assert tag_a == tag_b
    assert tag_a != container._IMAGE_TAG
    assert tag_a.startswith("cfengine-cli-test-agent-custom-")


def test_image_tag_for_sibling_dockerfiles_differ(tmp_path):
    tag_default = container._image_tag_for(str(tmp_path / "Dockerfile"))
    tag_rhel = container._image_tag_for(str(tmp_path / "Dockerfile.rhel"))
    assert tag_default != tag_rhel


# ---------------------------------------------------------------------------
# _ensure_image_built
# ---------------------------------------------------------------------------


def _record_runs(monkeypatch, returncode=0):
    seen_cmds = []
    monkeypatch.setattr(
        container.subprocess,
        "run",
        lambda cmd, **k: seen_cmds.append(cmd)
        or container.subprocess.CompletedProcess(cmd, returncode),
    )
    return seen_cmds


def test_ensure_image_built_passes_no_cache_only_when_rebuilding(monkeypatch):
    seen_cmds = _record_runs(monkeypatch)

    container._ensure_image_built(
        "/some/dir", "/some/dir/Dockerfile", "some-tag:latest", rebuild=False
    )
    container._ensure_image_built(
        "/some/dir", "/some/dir/Dockerfile", "some-tag:latest", rebuild=True
    )

    assert "--no-cache" not in seen_cmds[0]
    assert "--no-cache" in seen_cmds[1]


def test_ensure_image_built_builds_the_given_dockerfile(monkeypatch):
    seen_cmds = _record_runs(monkeypatch)

    container._ensure_image_built(
        "/some/dir", "/some/dir/Dockerfile.rhel", "some-tag:latest", rebuild=False
    )

    cmd = seen_cmds[0]
    assert cmd[cmd.index("-f") + 1] == "/some/dir/Dockerfile.rhel"
    assert cmd[-1] == "/some/dir"


def test_ensure_image_built_raises_on_build_failure(monkeypatch):
    _record_runs(monkeypatch, returncode=1)
    with pytest.raises(UserError):
        container._ensure_image_built(
            "/some/dir", "/some/dir/Dockerfile", "some-tag:latest", rebuild=False
        )


# ---------------------------------------------------------------------------
# _expand_directories
# ---------------------------------------------------------------------------


def test_expand_directories_finds_test_files_skipping_hidden_dirs(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.cf").write_text("")
    (tmp_path / "tests" / "lib.cf").write_text("")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "test_x.cf").write_text("")

    expanded = container._expand_directories([str(tmp_path)])

    assert expanded == [str(tmp_path / "tests" / "test_a.cf")]


# ---------------------------------------------------------------------------
# _bundle_names_declared_in
# ---------------------------------------------------------------------------


def test_bundle_names_declared_in_single_bundle(tmp_path):
    path = tmp_path / "test_foo.cf"
    path.write_text('bundle agent test_foo\n{\n  assert:\n    "x" pass => "true";\n}\n')
    assert container._bundle_names_declared_in(str(path)) == ["test_foo"]


def test_bundle_names_declared_in_excludes_bundles_without_assert_section(tmp_path):
    path = tmp_path / "test_foo.cf"
    path.write_text(
        'bundle agent variables\n{\n  vars:\n    "x" string => "1";\n}\n'
        '\nbundle agent test_foo\n{\n  assert:\n    "x" pass => "true";\n}\n'
    )
    assert container._bundle_names_declared_in(str(path)) == ["test_foo"]


def test_bundle_names_declared_in_ignores_comments_and_strings(tmp_path):
    path = tmp_path / "test_foo.cf"
    path.write_text(
        "# bundle agent commented_out\n"
        'bundle agent helper\n{\n  reports:\n    "assert: { in a string";\n}\n'
        '\nbundle agent test_foo\n{\n  assert:\n    "x" pass => "true";\n}\n'
    )
    assert container._bundle_names_declared_in(str(path)) == ["test_foo"]


def test_bundle_names_declared_in_namespaces_bundles(tmp_path):
    path = tmp_path / "test_foo.cf"
    path.write_text(
        'body file control\n{\n  namespace => "myns";\n}\n'
        '\nbundle agent test_foo\n{\n  assert:\n    "x" pass => "true";\n}\n'
    )
    assert container._bundle_names_declared_in(str(path)) == ["myns:test_foo"]


def test_bundle_names_declared_in_rejects_test_bundle_with_parameters(tmp_path):
    path = tmp_path / "test_foo.cf"
    path.write_text(
        'bundle agent test_foo(arg)\n{\n  assert:\n    "x" pass => "true";\n}\n'
    )
    with pytest.raises(UserError, match="takes parameters"):
        container._bundle_names_declared_in(str(path))


def test_bundle_names_declared_in_raises_user_error_on_unparsable_file(tmp_path):
    path = tmp_path / "test_foo.cf"
    path.write_text("bundle agent test_foo\n")
    with pytest.raises(UserError, match="Could not parse"):
        container._bundle_names_declared_in(str(path))


def test_bundle_names_declared_in_raises_without_declaration(tmp_path):
    path = tmp_path / "test_foo.cf"
    path.write_text("# no bundle here\n")
    with pytest.raises(UserError):
        container._bundle_names_declared_in(str(path))


def test_bundle_names_declared_in_raises_when_no_bundle_has_assert_section(tmp_path):
    path = tmp_path / "test_foo.cf"
    path.write_text('bundle agent variables\n{\n  vars:\n    "x" string => "1";\n}\n')
    with pytest.raises(UserError):
        container._bundle_names_declared_in(str(path))


# ---------------------------------------------------------------------------
# run_files_in_container
# ---------------------------------------------------------------------------


def test_run_files_in_container_raises_without_test_files(no_real_docker, tmp_path):
    lib = tmp_path / "lib.cf"
    lib.write_text("bundle agent lib {}\n")

    with pytest.raises(UserError):
        container.run_files_in_container([str(lib)])


_TEST_X = 'bundle agent test_x\n{\n  assert:\n    "x" pass => "true";\n}\n'


def _capture_run_and_parse(monkeypatch):
    calls = []

    def fake_run_and_parse(mount_args, script, test_names, image):
        calls.append(mount_args)
        return container.RunResults(set(test_names), {n: [] for n in test_names}, [])

    monkeypatch.setattr(container, "run_and_parse", fake_run_and_parse)
    monkeypatch.setattr(container, "print_report", lambda *a: 0)
    return calls


def test_run_files_in_container_mounts_the_project_dir(
    no_real_docker, monkeypatch, tmp_path
):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.cf").write_text(_TEST_X)
    monkeypatch.chdir(tmp_path)
    calls = _capture_run_and_parse(monkeypatch)

    container.run_files_in_container(["tests"])

    assert f"{tmp_path}:/mnt/project:ro" in calls[0]


def test_run_files_in_container_rejects_tests_outside_cwd(
    no_real_docker, monkeypatch, tmp_path
):
    (tmp_path / "test_x.cf").write_text(_TEST_X)
    (tmp_path / "sub").mkdir()
    monkeypatch.chdir(tmp_path / "sub")

    with pytest.raises(UserError):
        container.run_files_in_container([str(tmp_path / "test_x.cf")])


def test_run_cf_content_wraps_each_bundle_and_loads_the_test():
    content = container._run_cf_content(
        ["/mnt/project/tests/test_x.cf"], [("test_x", "tests/test_x.cf::test_x")]
    )

    assert '"/mnt/project/tests/test_x.cf"' in content
    assert '"cftest_start_0", "test_x", "cftest_done_0"' in content
    assert "[CFTEST-DONE] tests/test_x.cf::test_x" in content


def _capture_runner_dirs(monkeypatch):
    """Like _capture_run_and_parse, but collects {file name: contents} of each
    test's /mnt/runner."""
    runner_dirs = []

    def fake_run_and_parse(mount_args, script, test_names, image):
        [mount] = [m for m in mount_args if m.endswith(":/mnt/runner:ro")]
        runner_dir = mount.split(":")[0]
        contents = {}
        for name in os.listdir(runner_dir):
            with open(os.path.join(runner_dir, name)) as f:
                contents[name] = f.read()
        runner_dirs.append(contents)
        return container.RunResults(set(test_names), {n: [] for n in test_names}, [])

    monkeypatch.setattr(container, "run_and_parse", fake_run_and_parse)
    monkeypatch.setattr(container, "print_report", lambda *a: 0)
    return runner_dirs


def test_run_files_in_container_loads_modules(no_real_docker, monkeypatch, tmp_path):
    (tmp_path / "mod").mkdir()
    (tmp_path / "mod" / "main.cf").write_text("bundle agent mod {}\n")
    (tmp_path / "test_x.cf").write_text(_TEST_X)
    monkeypatch.chdir(tmp_path)
    runner_dirs = _capture_runner_dirs(monkeypatch)

    container.run_files_in_container(["test_x.cf"])

    # From the copy made with a strict umask, not the mount
    assert '"/mnt/project-copy/mod/main.cf"' in runner_dirs[0]["run.cf"]


def test_fixture_for_finds_the_fixture_of_a_test(tmp_path):
    (tmp_path / "fixtures").mkdir()
    (tmp_path / "fixtures" / "test_x.json").write_text("{}")
    assert container._fixture_for(str(tmp_path / "test_x.cf")) == str(
        tmp_path / "fixtures" / "test_x.json"
    )
    assert container._fixture_for(str(tmp_path / "test_y.cf")) is None


def test_run_files_in_container_uses_the_fixture_as_def_json(
    no_real_docker, monkeypatch, tmp_path
):
    (tmp_path / "tests" / "fixtures").mkdir(parents=True)
    (tmp_path / "tests" / "test_x.cf").write_text(_TEST_X)
    (tmp_path / "tests" / "fixtures" / "test_x.json").write_text('{"vars": {}}')
    monkeypatch.chdir(tmp_path)
    runner_dirs = _capture_runner_dirs(monkeypatch)

    container.run_files_in_container(["tests"])

    assert runner_dirs[0]["def.json"] == '{"vars": {}}'


# init_dockerfile


def test_init_dockerfile_copies_dockerfile_and_assert_module(tmp_path):
    assert container.init_dockerfile(str(tmp_path)) == 0
    assert (tmp_path / "Dockerfile").read_text().startswith("FROM ")
    assert (tmp_path / "assert-module" / "promise_agent.cf").is_file()


def test_init_dockerfile_refuses_to_overwrite(tmp_path):
    (tmp_path / "Dockerfile").write_text("mine")
    with pytest.raises(UserError):
        container.init_dockerfile(str(tmp_path))
    assert (tmp_path / "Dockerfile").read_text() == "mine"


# ---------------------------------------------------------------------------
# cfbs projects / --masterfiles
# ---------------------------------------------------------------------------


def test_run_setup_and_commit_raises_when_setup_fails(monkeypatch):
    monkeypatch.setattr(
        container.subprocess,
        "run",
        lambda *a, **k: container.subprocess.CompletedProcess(a, 1),
    )
    monkeypatch.setattr(container, "_docker_cleanup", lambda *a: None)

    with pytest.raises(UserError):
        container._run_setup_and_commit([], ["false"], "some-tag:latest")


def test_run_setup_and_commit_cleans_up_when_commit_fails(monkeypatch):
    def fake_run(cmd, **k):
        returncode = 1 if cmd[1] == "commit" else 0
        return container.subprocess.CompletedProcess(cmd, returncode, "", "disk full")

    cleaned = []
    monkeypatch.setattr(container.subprocess, "run", fake_run)
    monkeypatch.setattr(container, "_docker_cleanup", lambda *a: cleaned.append(a))

    with pytest.raises(UserError, match="disk full"):
        container._run_setup_and_commit([], ["true"], "some-tag:latest")
    assert cleaned and cleaned[0][0] == "rm"


def test_run_setup_and_commit_cleans_up_on_ctrl_c(monkeypatch):
    def fake_run(cmd, **k):
        raise KeyboardInterrupt

    cleaned = []
    monkeypatch.setattr(container.subprocess, "run", fake_run)
    monkeypatch.setattr(container, "_docker_cleanup", lambda *a: cleaned.append(a))

    with pytest.raises(KeyboardInterrupt):
        container._run_setup_and_commit([], ["true"], "some-tag:latest")
    assert cleaned and cleaned[0][:2] == ("rm", "-f")


def _agent_runs(project):
    """The policy files setup runs cf-agent on, in order."""
    return [
        c.split(" -KIf ")[1].split()[0].rsplit("/", 1)[-1]
        for c in project.setup_commands
        if " -KIf " in c
    ]


def test_project_setup_runs_update_then_promises_like_a_first_agent_run(tmp_path):
    (tmp_path / "promises.cf").write_text("")
    project = container._project_setup(str(tmp_path))
    [bootstrap] = [c for c in project.setup_commands if "--bootstrap" in c]
    assert "--skip-bootstrap-policy-run" in bootstrap
    assert _agent_runs(project) == ["update.cf", "promises.cf"]
    [update] = [c for c in project.setup_commands if "update.cf" in c]
    assert "persistent_disable_cf_execd" in update


def test_project_setup_can_skip_the_policy_run(tmp_path):
    (tmp_path / "promises.cf").write_text("")
    project = container._project_setup(str(tmp_path), run_policy_in_setup=False)
    assert _agent_runs(project) == ["update.cf"]


def test_project_setup_without_masterfiles_module_keeps_the_image_policy(tmp_path):
    project = container._project_setup(str(tmp_path))
    assert not any("rm -rf" in c for c in project.setup_commands)
    assert _agent_runs(project) == []


def test_project_setup_copies_with_a_strict_umask(tmp_path):
    (tmp_path / "modules").mkdir()
    project = container._project_setup(str(tmp_path))
    copies = [c for c in project.setup_commands if "cp -r" in c]
    assert len(copies) == 2
    assert all(c.startswith("(umask 022 && ") for c in copies)


def test_project_setup_ignores_assert_declaration_in_comments(tmp_path):
    (tmp_path / "services").mkdir()
    init = tmp_path / "services" / "init.cf"
    init.write_text("# promise agent assert\n")
    assert not container._project_setup(str(tmp_path)).declares_assert
    with open(container.assert_module_declaration_path()) as declaration:
        init.write_text(declaration.read())
    assert container._project_setup(str(tmp_path)).declares_assert


def test_run_files_in_container_tests_against_the_deployed_masterfiles(
    no_real_docker, monkeypatch, tmp_path
):
    (tmp_path / "test_x.cf").write_text(_TEST_X)
    (tmp_path / "masterfiles" / "services").mkdir(parents=True)
    (tmp_path / "masterfiles" / "promises.cf").write_text("")
    (tmp_path / "masterfiles" / "services" / "init.cf").write_text("")
    monkeypatch.chdir(tmp_path)
    runner_dirs = _capture_runner_dirs(monkeypatch)
    cleaned = []
    monkeypatch.setattr(container, "_run_setup_and_commit", lambda *a: "prepped")
    monkeypatch.setattr(container, "_docker_cleanup", lambda *a: cleaned.append(a))

    container.run_files_in_container(["test_x.cf"], "masterfiles")

    # At the end of the project's promises.cf, through its def.json
    assert "run.cf" not in runner_dirs[0]
    def_json = json.loads(runner_dirs[0]["def.json"])
    assert "/var/cfengine/masterfiles/services/init.cf" in def_json["inputs"]
    assert def_json["vars"]["control_common_bundlesequence_end"][1] == "test_x"
    assert cleaned == [("rmi", "prepped")]


def test_prepare_test_masterfiles_without_project_or_flag(monkeypatch):
    monkeypatch.setattr(container, "is_cfbs_repo", lambda: False)
    assert container.prepare_test_masterfiles(None) == (0, None)


def test_prepare_test_masterfiles_accepts_built_masterfiles(monkeypatch, tmp_path):
    monkeypatch.setattr(container, "is_cfbs_repo", lambda: False)
    (tmp_path / "promises.cf").write_text("")
    assert container.prepare_test_masterfiles(str(tmp_path)) == (0, str(tmp_path))


def test_prepare_test_masterfiles_rejects_dir_without_promises_cf(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(container, "is_cfbs_repo", lambda: False)
    with pytest.raises(UserError, match="promises.cf"):
        container.prepare_test_masterfiles(str(tmp_path))


def test_prepare_test_masterfiles_rejects_flag_in_cfbs_project(monkeypatch, tmp_path):
    monkeypatch.setattr(container, "is_cfbs_repo", lambda: True)
    with pytest.raises(UserError, match="cfbs project"):
        container.prepare_test_masterfiles(str(tmp_path))


def _scanned(monkeypatch, **counts):
    results = DeployResults(**counts)
    monkeypatch.setattr(container, "run_and_scan_asserts", lambda cmd: results)
    monkeypatch.setattr(container, "_run_setup_and_commit", lambda *a: "prepped")
    monkeypatch.setattr(container, "_docker_cleanup", lambda *a: None)


def test_run_in_container_reports_totals_when_asserts_are_present(
    no_real_docker, monkeypatch, tmp_path, capsys
):
    _scanned(monkeypatch, returncode=0, passed=2, failed=1, errors=0)
    (tmp_path / "promises.cf").write_text("")

    assert container.run_in_container(str(tmp_path)) == 1
    assert "2 passed, 1 failed, 0 errors" in capsys.readouterr().out


def test_run_in_container_returns_raw_exit_code_without_asserts(
    no_real_docker, monkeypatch, tmp_path
):
    _scanned(monkeypatch, returncode=7, passed=0, failed=0, errors=0)
    (tmp_path / "promises.cf").write_text("")

    assert container.run_in_container(str(tmp_path)) == 7


def test_run_in_container_counts_a_broken_run_as_an_error(
    no_real_docker, monkeypatch, tmp_path, capsys
):
    _scanned(monkeypatch, returncode=2, passed=1, failed=0, errors=0)
    (tmp_path / "promises.cf").write_text("")

    assert container.run_in_container(str(tmp_path)) == 2
    assert "1 passed, 0 failed, 1 errors" in capsys.readouterr().out


def test_run_in_container_needs_promises_cf(tmp_path):
    with pytest.raises(UserError, match="promises.cf"):
        container.run_in_container(str(tmp_path))


def test_merge_def_json_appends_the_test_to_the_project(tmp_path):
    (tmp_path / "def.json").write_text(
        '{"inputs": ["services/a.cf"], "vars": {"x": "project"}}'
    )
    fixture = tmp_path / "fixture.json"
    fixture.write_text('{"vars": {"x": "fixture", "y": "1"}}')

    merged = json.loads(
        container._merge_def_json(
            str(tmp_path), str(fixture), ["/mnt/t.cf"], ["cftest_start_0"]
        )
    )

    assert merged["inputs"] == ["services/a.cf", "/mnt/t.cf"]
    assert merged["vars"]["x"] == "fixture"
    assert merged["vars"]["y"] == "1"
    assert merged["vars"]["control_common_bundlesequence_end"] == ["cftest_start_0"]


def test_run_files_in_container_runs_policy_in_setup_only_for_test_only(
    no_real_docker, monkeypatch, tmp_path
):
    (tmp_path / "test_x.cf").write_text(_TEST_X)
    (tmp_path / "masterfiles").mkdir()
    (tmp_path / "masterfiles" / "promises.cf").write_text("")
    monkeypatch.chdir(tmp_path)
    runner_dirs = _capture_runner_dirs(monkeypatch)
    setups = []
    monkeypatch.setattr(
        container,
        "_run_setup_and_commit",
        lambda mounts, commands, image: setups.append(commands) or "prepped",
    )
    monkeypatch.setattr(container, "_docker_cleanup", lambda *a: None)

    container.run_files_in_container(["test_x.cf"], "masterfiles")
    container.run_files_in_container(["test_x.cf"], "masterfiles", test_only=True)

    assert [any("promises.cf" in c for c in s) for s in setups] == [False, True]
    assert ["run.cf" in files for files in runner_dirs] == [False, True]
