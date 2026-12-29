# This file is part of craft-application.
#
# Copyright 2023-2024 Canonical Ltd.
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
"""craft-parts lifecycle integration."""

from __future__ import annotations

import contextlib
import inspect
import os
import re
import threading
import types
from pathlib import Path
from typing import TYPE_CHECKING, Any

import craft_parts.errors as parts_errors
import craft_platforms
import distro
from craft_cli import CraftError, EmitterMode, emit
from craft_parts import (
    Action,
    ActionType,
    Features,
    LifecycleManager,
    PartsError,
    ProjectInfo,
    Step,
    StepInfo,
    callbacks,
)
from craft_parts.errors import CallbackRegistrationError
from craft_parts.plugins.plugins import set_plugin_group
from typing_extensions import override

from craft_application import errors, util
from craft_application.errors import EmptyBuildPlanError
from craft_application.services import base
from craft_application.util import repositories

if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Callable

    from craft_parts.plugins import Plugin

    from craft_application.application import AppMetadata
    from craft_application.services import ServiceFactory


ACTION_MESSAGES = types.MappingProxyType(
    {
        Step.PULL: types.MappingProxyType(
            {
                ActionType.RUN: "Pulling",
                ActionType.RERUN: "Repulling",
                ActionType.SKIP: "Skipping pull for",
                ActionType.UPDATE: "Updating sources for",
            }
        ),
        Step.OVERLAY: types.MappingProxyType(
            {
                ActionType.RUN: "Overlaying",
                ActionType.RERUN: "Re-overlaying",
                ActionType.SKIP: "Skipping overlay for",
                ActionType.UPDATE: "Updating overlay for",
                ActionType.REAPPLY: "Reapplying",
            }
        ),
        Step.BUILD: types.MappingProxyType(
            {
                ActionType.RUN: "Building",
                ActionType.RERUN: "Rebuilding",
                ActionType.SKIP: "Skipping build for",
                ActionType.UPDATE: "Updating build for",
            }
        ),
        Step.STAGE: types.MappingProxyType(
            {
                ActionType.RUN: "Staging",
                ActionType.RERUN: "Restaging",
                ActionType.SKIP: "Skipping stage for",
            }
        ),
        Step.PRIME: types.MappingProxyType(
            {
                ActionType.RUN: "Priming",
                ActionType.RERUN: "Repriming",
                ActionType.SKIP: "Skipping prime for",
            }
        ),
    }
)


def _get_parts_action_message(action: Action) -> str:
    """Get a user-readable message for a particular craft-parts action."""
    message = f"{ACTION_MESSAGES[action.step][action.action_type]} {action.part_name}"
    if action.reason:
        return message + f" ({action.reason})"
    return message


def _get_step(step_name: str) -> Step:
    """Get a lifecycle step by name."""
    if step_name.lower() == "overlay" and not Features().enable_overlay:
        raise RuntimeError("Invalid target step 'overlay'")
    steps = Step.__members__
    try:
        return steps[step_name.upper()]
    except KeyError:
        raise RuntimeError(f"Invalid target step {step_name!r}") from None


def _progress_accepts_slot() -> bool:
    """Return whether the installed craft-cli progress API accepts a slot."""
    parameters = inspect.signature(emit.progress).parameters.values()
    return any(
        parameter.name == "slot" or parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters
    )


_SLOT_OUTPUT_RE = re.compile(r"^<slot (-?\d+)> (.*)$")
_MAIN_SLOT = 0


class _SlotOutputRouter:
    """Route slot-marked parallel output to slot status lines."""

    encoding = "utf-8"

    def __init__(
        self,
        stream: Any,  # noqa: ANN401
        on_slot_output: Callable[[int, str], None] | None,
    ) -> None:
        self._stream = stream
        self._fd = stream if isinstance(stream, int) else None
        self._on_slot_output = on_slot_output
        self._buffer = ""
        # Slot-0 lines are held until the run ends; see _process_line.
        self._deferred: list[str] = []
        # craft-parts pumps stdout and stderr from separate threads into this
        # router, so buffer mutation and raw writes must be serialized.
        self._lock = threading.Lock()

    def fileno(self) -> int:
        """Return the underlying file descriptor."""
        if self._fd is not None:
            return self._fd
        return self._stream.fileno()

    def _write_raw(self, text: str) -> None:
        if not text:
            return
        if self._fd is not None:
            data = text.encode()
            while data:
                written = os.write(self._fd, data)
                data = data[written:]
        else:
            self._stream.write(text)

    def _process_line(self, line: str) -> None:
        match = _SLOT_OUTPUT_RE.match(line)
        if match:
            slot = int(match.group(1))
            content = match.group(2)
            if slot < 0:
                # Strip invalid (legacy negative) markers and show the content
                # as an ordinary line.
                self._write_raw(content + "\n")
                return
            if slot == _MAIN_SLOT:
                # craft-parts pumps parent-process output while descriptors 1
                # and 2 are redirected into the pump's own pipe, so anything
                # written from here in response (a progress update or a pipe
                # write that the craft-cli reader echoes back to fd 2) would be
                # captured again and sustain a feedback loop. Defer the lines
                # until release_deferred() runs after the executor restored
                # the descriptors. In brief mode the main row only carries
                # dispatch messages, so the output is dropped instead.
                if self._on_slot_output is None:
                    self._deferred.append(line)
                return
            if self._on_slot_output is not None:
                self._on_slot_output(slot, content)
                return
            # No callback (verbose or non-slot craft-cli): keep the marker so
            # each line retains its slot attribution.
        self._write_raw(line + "\n")

    def write(self, data: str) -> int:
        """Buffer and route output written by craft-parts."""
        with self._lock:
            self._buffer += data
            while "\n" in self._buffer:
                line, self._buffer = self._buffer.split("\n", 1)
                self._process_line(line)
        return len(data)

    def writelines(self, lines: Any) -> None:  # noqa: ANN401
        """Write an iterable of lines."""
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        """Process any buffered partial line and flush the underlying stream.

        Note that craft-parts' output sink calls this after every pumped
        line, so deferred slot-0 lines must NOT be released here: they would
        be written back into descriptors that are still redirected.
        """
        with self._lock:
            if self._buffer:
                line, self._buffer = self._buffer, ""
                self._process_line(line)
            if self._fd is None and hasattr(self._stream, "flush"):
                self._stream.flush()

    def release_deferred(self) -> None:
        """Forward deferred slot-0 lines to the underlying stream.

        Only call this after the executor has returned and craft-parts has
        restored the descriptors it redirects around parent-process actions;
        writing earlier would feed the pump its own output.
        """
        with self._lock:
            if not self._deferred:
                return
            deferred, self._deferred = self._deferred, []
            for deferred_line in deferred:
                self._write_raw(deferred_line + "\n")


class LifecycleService(base.AppService):
    """Create and manage the parts lifecycle.

    :param app: An AppMetadata object containing metadata about the application.
    :param project: The Project object that describes this project.
    :param work_dir: The working directory for parts processing.
    :param cache_dir: The cache directory for parts processing.
    :param build_plan: The filtered build plan of platforms that are valid for
        the running host.
    :param parallel_slots: The number of parallel execution slots to use.
    :param parallel_policy: The scheduling policy for parallel execution.
    :param lifecycle_kwargs: Additional keyword arguments are passed through to the
        LifecycleManager on initialisation.
    """

    def __init__(
        self,
        app: AppMetadata,
        services: ServiceFactory,
        *,
        work_dir: Path | str,
        cache_dir: Path | str,
        parallel_slots: int = 1,
        parallel_policy: str = "conservative",
        **lifecycle_kwargs: Any,
    ) -> None:
        super().__init__(app, services)
        self._work_dir = work_dir
        self._cache_dir = cache_dir
        self._parallel_slots = parallel_slots
        self._parallel_policy = parallel_policy
        # Retain the latest dispatch assignment for diagnostics and slot reporting.
        self._action_slots: dict[int, int | None] = {}
        self._slot_messages: dict[int, str] = {}
        self._manager_kwargs = lifecycle_kwargs
        self._lcm: LifecycleManager = None  # ty: ignore[invalid-assignment]
        self._requires_repack = False

    @override
    def setup(self) -> None:
        """Initialize the LifecycleManager with previously-set arguments."""
        # By default we can get the regular build. However, if there is no possible
        # build on the current machine, we get any build we can possibly do.
        # If the exhaustive build plan is still empty, error out.
        try:
            build = self._get_build()
        except EmptyBuildPlanError:
            build_plan = self._services.get("build_plan").create_build_plan(
                platforms=None,
                build_for=None,
                build_on=None,
            )
            if not build_plan:
                raise EmptyBuildPlanError
            build = build_plan[0]

        plugin_group = self.get_plugin_group(build)
        if plugin_group is not None:
            emit.debug(
                "A plugin group has been specified for the current build. "
                "This overrides any previous plugin configurations.\n"
                f"Build: {self._get_build()}\n"
                f"Plugins: {plugin_group}"
            )
            set_plugin_group(plugin_group)
        self._lcm = self._init_lifecycle_manager()
        self._services.get("project").update_project_environment(self._lcm.project_info)
        callbacks.register_post_step(self.post_prime, step_list=[Step.PRIME])
        callbacks.register_configure_overlay(repositories.enable_overlay_eol)

    @staticmethod
    def get_plugin_group(
        build_info: craft_platforms.BuildInfo,  # noqa: ARG004 (used by overrides)
    ) -> dict[str, type[Plugin]] | None:
        """Get the plugin group for a given build.

        If this returns a non-``None`` value, the LifecycleService sets the plugin
        group to that group when running the given build. If ``None`` is returned, the
        plugin groups feature is not used and an application must manually handle its
        plugin groups.

        The default implementation simply returns ``None``, as this is designed for an
        application to override in order to get the relevant plugin groups.

        :param build_info: The BuildInfo for the build.
        :returns: A dictionary that is an appropriate plugin group or ``None``.
        """
        return None

    def _get_build(self) -> craft_platforms.BuildInfo:
        """Get the build for this run."""
        plan = self._services.get("build_plan").plan()
        if not plan:
            raise errors.EmptyBuildPlanError
        return plan[0]

    def _validate_build_plan(self) -> None:
        """Validate that the build plan is usable for a lifecycle run."""
        build = self._build_info
        host_arch = craft_platforms.DebianArchitecture.from_host()
        if build.build_on != host_arch:
            raise errors.IncompatibleBuildOnError(host_arch, build.build_on)

        host_base = craft_platforms.DistroBase.from_linux_distribution(
            distro.LinuxDistribution()
        )
        if build.build_base.series == "devel":
            # If the build base is "devel", we don't try to match the specific
            # version as that is a moving target; Just ensure the systems are the
            # same.
            if build.build_base.distribution != host_base.distribution:
                raise errors.IncompatibleBaseError(
                    host_base, build.build_base, artifact_type=self._app.artifact_type
                )
        elif build.build_base != host_base:
            raise errors.IncompatibleBaseError(
                host_base, build.build_base, artifact_type=self._app.artifact_type
            )

    def _get_build_for(self) -> str:
        """Get the ``build_for`` architecture for craft-parts.

        The default behaviour is as follows:
        1. If the build plan's ``build_for`` is ``all``, use the host architecture.
        2. If it's anything else, use that.
        3. If it's undefined, use the host architecture.
        """
        # Note: we fallback to the host's architecture here if the build plan
        # is empty just to be able to create the LifecycleManager; this will
        # correctly fail later on when run() is called (but not necessarily when
        # something else like clean() is called).
        # We also use the host arch if the build-for is 'all'
        try:
            build = self._get_build()
        except errors.EmptyBuildPlanError:
            return util.get_host_architecture()
        if build.build_for != "all":
            return str(build.build_for)
        return util.get_host_architecture()

    def _wrap_parts_error(self, err: PartsError) -> errors.PartsLifecycleError:
        lifecycle_error = errors.PartsLifecycleError.from_parts_error(err)
        parallel_error_type = getattr(parts_errors, "ParallelActionError", None)
        if parallel_error_type is None or not isinstance(err, parallel_error_type):
            return lifecycle_error

        logs_dir = Path(self._work_dir) / ".parallel-logs"
        log_hint = f"Action logs can be found in {logs_dir}."
        lifecycle_error.details = (
            f"{lifecycle_error.details}\n{log_hint}"
            if lifecycle_error.details
            else log_hint
        )
        resolution_hint = (
            f"Check {logs_dir} for the failed action's output and traceback."
        )
        lifecycle_error.resolution = (
            f"{lifecycle_error.resolution}\n{resolution_hint}"
            if lifecycle_error.resolution
            else resolution_hint
        )
        return lifecycle_error

    def _init_lifecycle_manager(self) -> LifecycleManager:
        """Create and return the Lifecycle manager.

        An application may override this method if needed if the lifecycle
        manager needs to be called differently.
        """
        emit.debug(f"Initializing lifecycle manager in {self._work_dir}")
        emit.trace(f"Lifecycle: {repr(self)}")

        project_service = self._services.get("project")
        build_for = self._get_build_for()

        if self._project.package_repositories:
            self._manager_kwargs["package_repositories"] = (
                self._project.package_repositories
            )

        source_ignore_patterns = [
            ".craft",  # in case of unmanaged lifecycle run
            *self._app.source_ignore_patterns,
        ]

        # Ignore the test config file, the deprecated spread.yaml file,
        # .spread-reuse.* and spread to prevent repulling sources when test
        # files are changed.
        ignore_outdated = (
            source_ignore_patterns
            + [".spread-reuse.*"]
            + (
                [f"{self._app.name}-test.yaml", "spread.yaml", "spread"]
                if Path("spread/.extension").exists()
                else []
            )
        )

        self._manager_kwargs.setdefault("project_name", self._project.name)

        try:
            return LifecycleManager(
                {"parts": self._project.parts},
                application_name=self._app.name,
                arch=build_for,
                cache_dir=self._cache_dir,
                work_dir=self._work_dir,
                ignore_local_sources=source_ignore_patterns,
                ignore_outdated=ignore_outdated,
                parallel_build_count=util.get_parallel_build_count(self._app.name),
                project_vars=project_service.project_vars,
                track_stage_packages=True,
                partitions=project_service.partitions,
                **self._manager_kwargs,
            )
        except PartsError as err:
            raise self._wrap_parts_error(err) from err

    @property
    def prime_state_timestamp(self) -> float | None:
        """The timestamp of the most recently primed part's prime state file."""
        return self._lcm.get_prime_state_timestamp()

    @property
    def prime_dir(self) -> Path:
        """The path to the prime directory."""
        return self._lcm.project_info.dirs.prime_dir

    @property
    def project_info(self) -> ProjectInfo:
        """The lifecycle's ProjectInfo."""
        return self._lcm.project_info

    @property
    def requires_repack(self) -> bool:
        """Whether the most recent lifecycle run planned any non-skipped work."""
        return self._requires_repack

    def get_pull_assets(self, *, part_name: str) -> dict[str, Any] | None:
        """Obtain the part's pull state assets.

        :param part_name: The name of the part to get assets from.
        :return: The dictionary of the part's pull assets, or None if no state found.
        """
        return self._lcm.get_pull_assets(part_name=part_name)

    def get_primed_stage_packages(self, *, part_name: str) -> list[str] | None:
        """Obtain the list of primed stage packages.

        :param part_name: The name of the part to get primed stage packages from.
        :return: The sorted list of primed stage packages, or None if no state found.
        """
        return self._lcm.get_primed_stage_packages(part_name=part_name)

    def run(
        self,
        step_name: str | None,
        part_names: list[str] | None = None,
    ) -> None:
        """Run the lifecycle manager for the parts.

        :param step_name: The name of the target step (defaults to running the
            entire lifecycle)
        :param part_names: Which parts to build (defaults to all parts)
        """
        target_step = _get_step(step_name) if step_name else None
        self._requires_repack = False

        self._validate_build_plan()

        try:
            if self._project.package_repositories:
                emit.trace("Installing package repositories")
                repositories.install_package_repositories(
                    self._project.package_repositories,
                    self._lcm,
                    local_keys_path=self._get_local_keys_path(),
                )
                with contextlib.suppress(CallbackRegistrationError):
                    callbacks.register_configure_overlay(
                        repositories.install_overlay_repositories
                    )
            if target_step:
                emit.trace(f"Planning {step_name} for {part_names or 'all parts'}")
                actions = self._lcm.plan(target_step, part_names=part_names)
            else:
                actions = []

            self._requires_repack = any(
                action.action_type != ActionType.SKIP for action in actions
            )

            emit.progress("Initializing lifecycle")
            self._exec(actions)

        except PartsError as err:
            raise self._wrap_parts_error(err) from err
        except CraftError:
            # CraftError passthrough to be handled by the application.
            raise
        except RuntimeError as err:
            raise RuntimeError(f"Parts processing internal error: {err}") from err
        except OSError as err:
            raise errors.PartsLifecycleError.from_os_error(err) from err
        except Exception as err:
            raise errors.PartsLifecycleError(f"Unknown error: {str(err)}") from err

    def _exec(self, actions: list[Action]) -> None:  # noqa: PLR0912, PLR0915
        """Execute actions of the lifecycle.

        Applications must override this method to handle errors before craft-application.
        """
        self._action_slots.clear()
        self._slot_messages.clear()
        supports_parallel = self._supports_parallel_execution()
        with self._get_action_executor(supports_parallel=supports_parallel) as aex:
            if self._parallel_slots <= 1 or not supports_parallel:
                for action in actions:
                    message = _get_parts_action_message(action)
                    emit.progress(message)
                    with emit.open_stream() as stream:
                        aex.execute(action, stdout=stream, stderr=stream)
            elif actions:
                brief_slots = (
                    emit.get_mode() == EmitterMode.BRIEF and _progress_accepts_slot()
                )
                if brief_slots:
                    emit.progress(
                        self._format_slot_status(_MAIN_SLOT, self._main_status()),
                        slot=_MAIN_SLOT,
                    )
                    for slot in range(1, self._parallel_slots + 1):
                        emit.progress(self._format_slot_status(slot), slot=slot)
                        self._set_slot_done(slot, ok=True)
                supports_completion = self._supports_completion(aex)
                # Worker output is replayed in plan order after completion and
                # carries a slot number but no action identity.  It must not
                # reactivate a completed slot or overwrite a later action.
                # Keep it in the log; verbose mode still displays the stream.
                if brief_slots and supports_completion:
                    on_slot_output = self._log_slot_output
                else:
                    on_slot_output = self._update_slot_output if brief_slots else None
                with contextlib.ExitStack() as stack:
                    if brief_slots:
                        clear_slot_block = getattr(emit, "clear_slot_block", None)
                        if clear_slot_block is not None:
                            stack.callback(clear_slot_block)
                    stream = stack.enter_context(emit.open_stream())
                    output_stream = _SlotOutputRouter(stream, on_slot_output)
                    run_completed = False
                    active_slots: set[int] = set()
                    slot_results: dict[int, bool] = {}
                    report_dispatch = self._report_dispatch(actions)
                    main_busy = False

                    def on_dispatch(index: int, slot: int | None) -> None:
                        nonlocal main_busy
                        if slot == _MAIN_SLOT:
                            main_busy = True
                        elif slot is not None and slot > _MAIN_SLOT:
                            active_slots.add(slot)
                            slot_results.pop(slot, None)
                            if brief_slots and main_busy:
                                emit.progress(self._main_status(), slot=_MAIN_SLOT)
                                main_busy = False
                        report_dispatch(index, slot)

                    def on_complete(_index: int, slot: int | None, ok: bool) -> None:  # noqa: FBT001
                        nonlocal main_busy
                        if slot == _MAIN_SLOT and brief_slots:
                            emit.progress(self._main_status(), slot=_MAIN_SLOT)
                            main_busy = False
                        elif slot is not None and slot > _MAIN_SLOT:
                            active_slots.discard(slot)
                            slot_results[slot] = ok
                            if brief_slots:
                                self._set_slot_done(slot, ok=ok)

                    try:
                        execute_kwargs = {
                            "stdout": output_stream,
                            "stderr": output_stream,
                            "on_dispatch": on_dispatch,
                        }
                        if supports_completion:
                            execute_kwargs["on_complete"] = on_complete
                        aex.execute(actions, **execute_kwargs)
                        run_completed = True
                    finally:
                        # Release deferred output only now: execute()
                        # returning means craft-parts has restored the
                        # descriptors it redirects around parent-process
                        # actions, so the lines can no longer echo back into
                        # the pump.
                        try:
                            output_stream.flush()
                            output_stream.release_deferred()
                        finally:
                            if brief_slots:
                                self._set_slot_done(_MAIN_SLOT, ok=run_completed)
                                if supports_completion:
                                    for slot in range(1, self._parallel_slots + 1):
                                        ok = slot_results.get(
                                            slot,
                                            run_completed or slot not in active_slots,
                                        )
                                        self._set_slot_done(slot, ok=ok)
                                else:
                                    self._mark_slots_done(ok=run_completed)

    def _main_status(self) -> str:
        """Return the placeholder shown on the main row when idle."""
        return "Running the parts lifecycle"

    def _supports_parallel_execution(self) -> bool:
        """Return whether the installed craft-parts supports parallel execution."""
        try:
            action_executor = self._lcm.action_executor
            spec_class = getattr(self._lcm, "_spec_class", None)
            if spec_class is not None:
                action_executor = spec_class.action_executor
            parameters = inspect.signature(action_executor).parameters
        except (TypeError, ValueError):
            return False

        return {"slots", "overlay_policy", "prime_policy"}.issubset(parameters)

    @staticmethod
    def _supports_completion(action_executor: object) -> bool:
        """Return whether the action executor exposes completion callbacks."""
        execute = getattr(action_executor, "execute", None)
        if not callable(execute):
            return False
        try:
            parameters = inspect.signature(execute).parameters
        except (TypeError, ValueError):
            return False
        return "on_complete" in parameters

    def _get_action_executor(self, *, supports_parallel: bool) -> Any:  # noqa: ANN401
        """Get an action executor compatible with the installed craft-parts."""
        if not supports_parallel:
            return self._lcm.action_executor()
        return self._lcm.action_executor(
            slots=self._parallel_slots,
            overlay_policy=self._parallel_policy,
            prime_policy=self._parallel_policy,
        )

    @staticmethod
    def _format_slot_status(
        slot: int, message: str = "", *, output: str | None = None
    ) -> str:
        """Format the status line for a parallel execution slot.

        The main slot (0) renders as a plain serial-style message with no
        label; worker slots are prefixed with ``Slot NN:``.
        """
        if slot <= _MAIN_SLOT:
            text = message
        else:
            text = f"Slot {slot:02d}:"
            if message:
                text = f"{text} {message}"
        if output:
            text = f"{text}  {output}" if text else output
        return text

    def _update_slot_output(self, slot: int, content: str) -> None:
        """Update a slot's status line with output produced by its action."""
        if not content:
            return
        message = self._slot_messages.get(slot, "")
        emit.progress(
            self._format_slot_status(slot, message, output=content),
            slot=slot,
        )

    @staticmethod
    def _log_slot_output(slot: int, content: str) -> None:
        """Log replayed worker output without changing a slot's current status."""
        emit.verbose(f"<slot {slot}> {content}")

    @staticmethod
    def _set_slot_done(slot: int, *, ok: bool) -> None:
        slot_done = getattr(emit, "slot_done", None)
        if slot_done is not None:
            slot_done(slot, ok=ok)

    def _mark_slots_done(self, *, ok: bool) -> None:
        """Show the final status glyph on each worker slot line.

        This is the fallback for craft-parts versions that report dispatch events
        but no completion events: the end of the executor run is the closest
        completion signal, so every worker slot gets a check mark when the run
        succeeded and a cross otherwise. Requires ``emit.slot_done`` (a
        craft-cli with per-slot status glyphs); older versions are skipped. The
        main slot has no status glyph and is skipped.
        """
        for slot in range(1, self._parallel_slots + 1):
            self._set_slot_done(slot, ok=ok)

    def _report_dispatch(
        self,
        actions: list[Action],
    ) -> Callable[[int, int | None], None]:
        def on_dispatch(action_index: int, slot: int | None) -> None:
            self._action_slots[action_index] = slot
            message = _get_parts_action_message(actions[action_index])
            if slot is None:
                emit.progress(message)
                return
            self._slot_messages[slot] = message
            if _progress_accepts_slot():
                emit.progress(self._format_slot_status(slot, message), slot=slot)
            else:
                emit.progress(f"<slot {slot}> {message}")

        return on_dispatch

    def post_prime(self, step_info: StepInfo) -> bool:
        """Perform any necessary post-lifecycle modifications to the prime directory.

        This method should be idempotent and meet the requirements for a craft-parts
        callback. It is added as a post-prime callback during the setup phase.

        NOTE: This is not guaranteed to run in any particular order if other callbacks
        are added to the prime step.
        """
        if step_info.step != Step.PRIME:
            raise RuntimeError(f"Post-prime hook called after step: {step_info.step}")
        return False

    def clean(self, part_names: list[str] | None = None) -> None:
        """Remove lifecycle artifacts.

        :param part_names: The names of the parts to clean. If unspecified, all parts
            will be cleaned.
        """
        if part_names:
            message = "Cleaning parts: " + ", ".join(part_names)
        else:
            message = "Cleaning all parts"

        emit.progress(message)
        self._lcm.clean(part_names=part_names)

    @staticmethod
    def previous_step_name(step_name: str) -> str | None:
        """Get the name of the step immediately previous to `step_name`.

        Returns None if `step_name` is the first one (pull).
        """
        step = _get_step(step_name)
        previous_steps = step.previous_steps()
        return previous_steps[-1].name.lower() if previous_steps else None

    def __repr__(self) -> str:
        work_dir = self._work_dir
        cache_dir = self._cache_dir
        return (
            f"{self.__class__.__name__}({self._app!r}, "
            f"{work_dir=}, {cache_dir=}, **{self._manager_kwargs!r})"
        )

    def _get_local_keys_path(self) -> Path | None:
        """Return a directory with public keys for package-repositories.

        This default implementation does not support local keys; it should be
        overridden by subclasses that do.
        """
        return None
