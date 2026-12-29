# This file is part of craft_application.
#
# Copyright 2023 Canonical Ltd.
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU Lesser General Public License version 3, as
# published by the Free Software Foundation.
#
# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranties of MERCHANTABILITY,
# SATISFACTORY QUALITY, or FITNESS FOR A PARTICULAR PURPOSE.
# See the GNU Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public License along
# with this program.  If not, see <http://www.gnu.org/licenses/>.
"""Integration tests for parts lifecycle."""

import inspect
import multiprocessing
import os
import re
import sys
import textwrap
from collections.abc import Mapping
from pathlib import Path
from unittest import mock

import craft_cli
import craft_parts
import pytest
import pytest_check
from craft_application.services.lifecycle import LifecycleService
from craft_application.util import yaml
from craft_parts import callbacks
from craft_parts.executor import ExecutionContext
from craft_parts.plugins import plugins
from craft_parts.plugins.nil_plugin import NilPlugin

try:
    from craft_parts.parallel.slot_executor import SlotExecutor
except ImportError:
    SlotExecutor = None


def _tree(root: Path) -> dict[str, tuple[str, bytes | str | None]]:
    """Return a comparable representation of a project tree."""
    result: dict[str, tuple[str, bytes | str | None]] = {}
    for entry in sorted(root.rglob("*")):
        relative = entry.relative_to(root)
        if ".parallel-logs" in relative.parts:
            continue
        if entry.is_symlink():
            result[str(relative)] = (
                "link",
                str(entry.readlink()).replace(str(root), "<root>"),
            )
        elif entry.is_file():
            contents = entry.read_bytes().replace(str(root).encode(), b"<root>")
            result[str(relative)] = ("file", contents)
        elif entry.is_dir():
            result[str(relative)] = ("dir", None)
    return result


def _state_files(root: Path) -> dict[str, object]:
    """Return parsed step state files keyed by their path in the run root."""
    result: dict[str, object] = {}
    parts_dir = root / "work" / "parts"
    if not parts_dir.exists():
        return result
    for path in sorted(parts_dir.glob("*/state/*")):
        if path.is_file():
            key = path.relative_to(root).as_posix()
            result[key] = yaml.safe_yaml_load(path.read_text())
    return result


def _marker_sequence(output: str) -> list[str]:
    """Return the action output markers in the order they were displayed.

    Parallel worker output carries ``<slot N>`` labels inserted by craft-parts
    and craft-cli; remove them so serial and parallel runs compare equal.
    """
    markers = []
    for line in output.splitlines():
        cleaned = re.sub(r"<slot \d+> ", "", line.strip())
        if cleaned.startswith(":: out:"):
            markers.append(cleaned)
    return markers


def _describe_mismatch(
    serial: Mapping[str, object], parallel: Mapping[str, object]
) -> str:
    """Summarize which keys are missing, extra, or content-mismatched."""
    only_serial = sorted(set(serial) - set(parallel))
    only_parallel = sorted(set(parallel) - set(serial))
    mismatched = sorted(
        key for key in set(serial) & set(parallel) if serial[key] != parallel[key]
    )
    return (
        f"only in serial {only_serial}, only in parallel {only_parallel}, "
        f"content differs {mismatched}"
    )


def _compare_runs(
    serial_root: Path,
    parallel_root: Path,
    serial_output: str,
    parallel_output: str,
    *,
    allow_parallel_extras: bool,
) -> list[str]:
    """Compare the observable results of serial and parallel runs."""
    problems: list[str] = []
    serial_tree = _tree(serial_root)
    parallel_tree = _tree(parallel_root)
    serial_states = _state_files(serial_root)
    parallel_states = _state_files(parallel_root)

    if allow_parallel_extras:
        for key, value in serial_tree.items():
            if key not in parallel_tree or parallel_tree[key] != value:
                problems.append(f"tree[{key!r}] differs")
        for key, value in serial_states.items():
            if key not in parallel_states or parallel_states[key] != value:
                problems.append(f"state[{key!r}] differs")
    else:
        if serial_tree != parallel_tree:
            problems.append(
                "project trees differ: "
                + _describe_mismatch(serial_tree, parallel_tree)
            )
        if serial_states != parallel_states:
            problems.append(
                "state files differ: "
                + _describe_mismatch(serial_states, parallel_states)
            )

    serial_markers = _marker_sequence(serial_output)
    parallel_markers = _marker_sequence(parallel_output)
    # Exact order matters: the parallel scheduler releases captured output
    # in plan order (not completion order), so markers must match serial.
    # If emission ordering ever changes deliberately, relax this comparison.
    if serial_markers != parallel_markers:
        problems.append(
            f"output marker sequences differ: {serial_markers} != {parallel_markers}"
        )

    return problems


def _part_script(name: str, *, fail: bool = False) -> str:
    """Build an override-build script that emits markers and creates a file."""
    lines = [f'echo "out:{name}"']
    if fail:
        lines.append("exit 1")
    else:
        lines.extend(
            [
                'mkdir -p "${CRAFT_PART_INSTALL}/usr/bin"',
                f'printf "%s" "{name}" > "${{CRAFT_PART_INSTALL}}/usr/bin/{name}"',
            ]
        )
    return "\n".join(lines)


_SCENARIOS = {
    "independent": {
        "a": {"plugin": "nil", "override-build": _part_script("a")},
        "b": {"plugin": "nil", "override-build": _part_script("b")},
    },
    "chain": {
        "a": {"plugin": "nil", "override-build": _part_script("a")},
        "b": {
            "plugin": "nil",
            "after": ["a"],
            "override-build": _part_script("b"),
        },
        "c": {"plugin": "nil", "override-build": _part_script("c")},
    },
    "failing-build": {
        "a": {"plugin": "nil", "override-build": _part_script("a")},
        "b": {
            "plugin": "nil",
            "after": ["a"],
            "override-build": _part_script("b", fail=True),
        },
        "c": {"plugin": "nil", "override-build": _part_script("c")},
    },
}


@pytest.fixture(
    params=[
        pytest.param({"my-part": {"plugin": "nil"}}, id="basic"),
        pytest.param(
            {"my-part": {"plugin": "nil"}, "your-part": {"plugin": "nil"}},
            id="two-parts",
        ),
    ]
)
def parts_lifecycle(app_metadata, fake_project, fake_services, tmp_path, request):
    fake_services.get("project").set(fake_project)
    fake_project.parts = request.param

    service = LifecycleService(
        app_metadata,
        fake_services,
        work_dir=tmp_path / "work",
        cache_dir=tmp_path / "cache",
    )
    service.setup()
    return service


@pytest.mark.skipif(
    SlotExecutor is None or "fork" not in multiprocessing.get_all_start_methods(),
    reason="parallel lifecycle execution requires experimental craft-parts and fork",
)
@pytest.mark.parametrize("scenario", list(_SCENARIOS))
def test_run_parallel(
    app_metadata,
    fake_project,
    fake_services,
    tmp_path,
    build_plan_service,
    mocker,
    request,
    capfd,
    monkeypatch,
    scenario,
):
    assert SlotExecutor is not None
    monkeypatch.setattr(sys, "stdout", sys.__stdout__)
    monkeypatch.setattr(sys, "stderr", sys.__stderr__)
    request.addfinalizer(callbacks.unregister_all)
    fake_services.get("project").set(fake_project)
    fake_project.parts = _SCENARIOS[scenario]
    failing = scenario == "failing-build"

    def run(run_root: Path, *, slots: int, policy: str) -> craft_cli.CraftError | None:
        callbacks.unregister_all()
        build_plan_service.setup()
        build_plan_service.set_platforms("s390x")
        service = LifecycleService(
            app_metadata,
            fake_services,
            work_dir=run_root / "work",
            cache_dir=run_root / "cache",
            parallel_slots=slots,
            parallel_policy=policy,
        )
        service.setup()
        try:
            service.run("prime")
        except craft_cli.CraftError as err:
            return err
        assert service.prime_dir.is_dir()
        return None

    serial_root = tmp_path / "serial"
    parallel_root = tmp_path / "parallel"

    parallel_result = None
    original_run = SlotExecutor.run

    def capture_run(executor: SlotExecutor):
        nonlocal parallel_result
        parallel_result = original_run(executor)
        return parallel_result

    mocker.patch.object(SlotExecutor, "run", capture_run)
    craft_cli.emit.init(
        craft_cli.EmitterMode.VERBOSE,
        "testcraft",
        "hi",
        log_filepath=tmp_path / "emitter.log",
    )
    try:
        capfd.readouterr()
        serial_error = run(serial_root, slots=1, policy="conservative")
        serial_output = capfd.readouterr().err
        parallel_error = run(parallel_root, slots=3, policy="aggressive")
        parallel_output = capfd.readouterr().err
    finally:
        craft_cli.emit.ended_ok()

    if failing:
        assert serial_error is not None
        assert parallel_error is not None
    else:
        assert serial_error is None
        assert parallel_error is None
    problems = _compare_runs(
        serial_root,
        parallel_root,
        serial_output,
        parallel_output,
        allow_parallel_extras=failing,
    )
    assert not problems, "\n".join(problems)
    assert parallel_result is not None
    assert parallel_result.max_concurrent > 1
    dispatched_slots = set(re.findall(r"<slot (\d+)> ", parallel_output))
    assert len(dispatched_slots) >= 2, parallel_output


def test_parallel_differential_comparison_detects_mismatch(tmp_path):
    """Negative control: the differential comparison rejects a corrupted run."""
    serial_root = tmp_path / "serial"
    parallel_root = tmp_path / "parallel"
    for root in (serial_root, parallel_root):
        (root / "work" / "prime" / "usr" / "bin").mkdir(parents=True)
        (root / "work" / "prime" / "usr" / "bin" / "a").write_text("a")
        state_dir = root / "work" / "parts" / "a" / "state"
        state_dir.mkdir(parents=True)
        (state_dir / "build").write_text("files: []\n")
    output = ":: out:a\n"

    assert (
        _compare_runs(
            serial_root,
            parallel_root,
            output,
            output,
            allow_parallel_extras=False,
        )
        == []
    )

    (parallel_root / "work" / "prime" / "usr" / "bin" / "a").write_text("changed")
    assert any(
        "project trees differ" in problem
        for problem in _compare_runs(
            serial_root,
            parallel_root,
            output,
            output,
            allow_parallel_extras=False,
        )
    )

    (parallel_root / "work" / "prime" / "usr" / "bin" / "a").write_text("a")
    (parallel_root / "work" / "parts" / "a" / "state" / "build").write_text(
        "files:\n  - changed\n"
    )
    assert any(
        "state files differ" in problem
        for problem in _compare_runs(
            serial_root,
            parallel_root,
            output,
            output,
            allow_parallel_extras=False,
        )
    )

    (parallel_root / "work" / "parts" / "a" / "state" / "build").write_text(
        "files: []\n"
    )
    problems = _compare_runs(
        serial_root,
        parallel_root,
        output,
        "",
        allow_parallel_extras=False,
    )
    assert any("output marker sequences differ" in problem for problem in problems)


@pytest.mark.skipif(
    SlotExecutor is None
    or "fork" not in multiprocessing.get_all_start_methods()
    or "on_complete" not in inspect.signature(ExecutionContext.execute).parameters,
    reason="parallel completion requires craft-parts completion callbacks and fork",
)
def test_parallel_brief_completion_with_real_executor(
    app_metadata,
    fake_project,
    fake_services,
    tmp_path,
    build_plan_service,
    monkeypatch,
    mocker,
    request,
):
    monkeypatch.setattr(sys, "stdout", sys.__stdout__)
    monkeypatch.setattr(sys, "stderr", sys.__stderr__)
    request.addfinalizer(callbacks.unregister_all)
    fake_services.get("project").set(fake_project)
    fake_project.parts = _SCENARIOS["independent"]
    build_plan_service.setup()
    build_plan_service.set_platforms("s390x")
    service = LifecycleService(
        app_metadata,
        fake_services,
        work_dir=tmp_path / "work",
        cache_dir=tmp_path / "cache",
        parallel_slots=2,
    )
    service.setup()
    craft_cli.emit.init(
        craft_cli.EmitterMode.BRIEF,
        "testcraft",
        "hi",
        log_filepath=tmp_path / "emitter.log",
    )
    done = mocker.spy(craft_cli.emit, "slot_done")
    try:
        service.run("build")
        worker_calls = [call for call in done.call_args_list if call.args[0] in (1, 2)]
        # Only the two idle slot calls happen up front; extra worker calls come
        # from action completion callbacks.
        assert len(worker_calls) > 2
        assert all(call.kwargs["ok"] for call in done.call_args_list)
    finally:
        craft_cli.emit.ended_ok()


@pytest.mark.parametrize(
    "plugin_group",
    [
        *(pytest.param(group.value, id=group.name) for group in plugins.PluginGroup),
        pytest.param({"nil": NilPlugin}, id="nil-only"),
    ],
)
def test_setup_with_different_plugin_group(
    tmp_path, app_metadata, fake_project, fake_services, plugin_group
):
    try:
        lifecycle_service = LifecycleService(
            app=app_metadata,
            services=fake_services,
            work_dir=tmp_path,
            cache_dir=tmp_path / "cache",
        )

        lifecycle_service.get_plugin_group = mock.Mock(return_value=plugin_group)

        lifecycle_service.setup()

        assert craft_parts.plugins.get_registered_plugins() == plugin_group
    finally:
        craft_parts.plugins.plugins.unregister_all()


@pytest.mark.slow
def test_run_and_clean_all_parts(
    parts_lifecycle: LifecycleService, build_plan_service, emitter, check, tmp_path
):
    build_plan_service.setup()  # Reset the build plan
    build_plan_service.set_platforms("s390x")

    parts_lifecycle.run("prime")

    with check:
        emitter.assert_trace("Planning prime for all parts")

    emitter.interactions = []

    parts_lifecycle.clean()

    with check:
        emitter.assert_progress("Cleaning all parts")

    pytest_check.is_false([*(tmp_path / "work").iterdir()])


@pytest.mark.slow
def test_run_and_clean_my_part(parts_lifecycle, build_plan_service, emitter, check):
    build_plan_service.setup()  # Reset the build plan
    build_plan_service.set_platforms("s390x")

    parts_lifecycle.run("prime", ["my-part"])

    with check:
        emitter.assert_trace("Planning prime for ['my-part']")

    emitter.interactions = []

    parts_lifecycle.clean(["my-part"])

    with check:
        emitter.assert_progress("Cleaning parts: my-part")


@pytest.mark.slow
def test_lifecycle_messages_no_duplicates(
    parts_lifecycle, build_plan_service, request, capsys
):
    build_plan_service.setup()  # Reset the build plan
    build_plan_service.set_platforms("s390x")
    if request.node.callspec.id != "basic":
        pytest.skip("Hardcoded expected output assumes 'basic' lifecycle parts.")

    craft_cli.emit.set_mode(craft_cli.EmitterMode.VERBOSE)
    parts_lifecycle.run("prime")

    _, stderr = capsys.readouterr()

    expected_output = textwrap.dedent(
        """\
        Pulling my-part
        Building my-part
        Staging my-part
        Priming my-part
        """
    )

    assert expected_output in stderr


@pytest.mark.flaky(
    reruns=3,
    reason="Overlay integration involves keyservers and repositories, which can be flaky",
)
@pytest.mark.slow
@pytest.mark.usefixtures("enable_overlay")
def test_package_repositories_in_overlay(
    app_metadata,
    fake_project,
    fake_services,
    build_plan_service,
    tmp_path,
    mocker,
):
    build_plan_service.setup()  # Reset the build plan
    build_plan_service.set_platforms("s390x")
    fake_services.get("project").set(fake_project)
    # Mock overlay-related calls that need root; we won't be actually installing
    # any packages, just checking that the repositories are correctly installed
    # in the overlay.
    mocker.patch("craft_parts.overlays.OverlayManager.refresh_packages_list")
    mocker.patch("craft_parts.overlays.OverlayManager.download_packages")
    mocker.patch("craft_parts.overlays.OverlayManager.install_packages")
    mocker.patch.object(os, "geteuid", return_value=0)

    parts = {
        "with-overlay": {
            "plugin": "nil",
            "overlay-packages": ["hello"],
        }
    }
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    base_dir = tmp_path / "base"
    base_dir.mkdir()

    base_layer_dir = base_dir / "base"
    base_layer_dir.mkdir()

    # Create a fake Apt installation inside the base layer dir
    (base_layer_dir / "etc/apt").mkdir(parents=True)
    (base_layer_dir / "etc/apt/keyrings").mkdir()
    (base_layer_dir / "etc/apt/sources.list.d").mkdir()
    (base_layer_dir / "etc/apt/preferences.d").mkdir()

    package_repositories = [
        {"type": "apt", "ppa": "mozillateam/ppa", "priority": "always"}
    ]

    # Mock the installation of package repositories in the base system, as that
    # is undesired and will fail without root.
    mocker.patch("craft_application.util.repositories.install_package_repositories")

    # Mock apt key install to avoid failures in keyserver access from the test runners
    def fake_install_key(self, *, key_id: str, key_server: str):
        apt_path = tmp_path / "work/overlay/overlay/etc/apt"
        keyring_path = apt_path / "keyrings/craft-9BE21867.gpg"
        keyring_path.parent.mkdir(parents=True, exist_ok=True)
        keyring_path.touch()
        sources_path = apt_path / "sources.list.d/craft-ppa-mozillateam_ppa.sources"
        sources_path.parent.mkdir(parents=True, exist_ok=True)
        sources_path.touch()

    mocker.patch(
        "craft_archives.repo.apt_key_manager.AptKeyManager.install_key_from_keyserver",
        new=fake_install_key,
    )
    mocker.patch(
        "craft_archives.repo.apt_sources_manager.AptSourcesManager._install_sources"
    )

    fake_project.package_repositories = package_repositories
    fake_project.parts = parts
    service = LifecycleService(
        app_metadata,
        fake_services,
        project=fake_project,
        work_dir=work_dir,
        cache_dir=tmp_path / "cache",
        platform=None,
        base_layer_dir=base_layer_dir,
        base_layer_hash=b"deadbeef",
    )
    service.setup()
    service.run("prime")
    # pylint: disable=protected-access
    parts_lifecycle = service._lcm

    overlay_apt = parts_lifecycle.project_info.overlay_dir / "packages/etc/apt"
    assert overlay_apt.is_dir()

    # Checking that the files are present should be enough
    pytest_check.is_true((overlay_apt / "keyrings/craft-9BE21867.gpg").is_file())
    pytest_check.is_true(
        (overlay_apt / "sources.list.d/craft-ppa-mozillateam_ppa.sources").is_file()
    )
    pytest_check.is_true((overlay_apt / "preferences.d/craft-archives").is_file())
