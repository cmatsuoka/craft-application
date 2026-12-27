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

import multiprocessing
import os
import re
import textwrap
from pathlib import Path
from unittest import mock

import craft_cli
import craft_parts
import pytest
import pytest_check
from craft_application.services.lifecycle import LifecycleService
from craft_parts import callbacks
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
def test_run_parallel(
    app_metadata,
    fake_project,
    fake_services,
    tmp_path,
    build_plan_service,
    mocker,
    request,
    capfd,
):
    assert SlotExecutor is not None
    request.addfinalizer(callbacks.unregister_all)
    fake_services.get("project").set(fake_project)
    fake_project.parts = {
        "my-part": {"plugin": "nil"},
        "your-part": {"plugin": "nil"},
    }

    def run(run_root: Path, *, slots: int, policy: str) -> None:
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
        service.run("prime")
        assert service.prime_dir.is_dir()

    serial_root = tmp_path / "serial"
    parallel_root = tmp_path / "parallel"
    run(serial_root, slots=1, policy="conservative")

    parallel_result = None
    original_run = SlotExecutor.run

    def capture_run(executor: SlotExecutor):
        nonlocal parallel_result
        parallel_result = original_run(executor)
        return parallel_result

    mocker.patch.object(SlotExecutor, "run", capture_run)
    craft_cli.emit.init(
        craft_cli.EmitterMode.BRIEF, "testcraft", "hi", streaming_brief=True
    )
    try:
        run(parallel_root, slots=3, policy="aggressive")
    finally:
        craft_cli.emit.ended_ok()
    parallel_output = capfd.readouterr().err

    assert _tree(serial_root) == _tree(parallel_root)
    assert parallel_result is not None
    assert parallel_result.max_concurrent > 1
    dispatched_slots = set(re.findall(r"<slot (\d+)> ", parallel_output))
    assert len(dispatched_slots) >= 2, parallel_output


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
