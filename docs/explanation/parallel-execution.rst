.. meta::
    :description: How Craft Application configures and reports parallel lifecycle execution, including slots, scheduling policies, and limits.

.. _explanation-parallel-execution:

Parallel lifecycle execution
============================

Craft Application can execute independent lifecycle actions concurrently by
using multiple execution slots. The behaviour is controlled by two global
command-line options, ``--slots`` and ``--parallel-policy``. Both options are
available on every application built with Craft Application and can appear
before or after the command name.

Configuration
-------------

``--slots`` sets the number of concurrent lifecycle action slots. It must be an
integer greater than or equal to ``1`` and defaults to ``1``. With one slot,
lifecycle actions run serially, as they did before parallel execution was
introduced.

``--parallel-policy`` sets the scheduling policy and accepts ``conservative``
(the default) or ``aggressive``. Values are validated when arguments are parsed.

In addition to the command line, the values can be configured through the
application's configuration model fields ``slots`` and ``parallel_policy``. The
command-line option takes precedence over configuration. Configuration is
resolved in the same order as other configurable values: the app-prefixed
environment variable (such as ``<APP>_SLOTS`` or ``<APP>_PARALLEL_POLICY``),
then the general ``CRAFT_*`` environment variable, then any extra handlers,
snap configuration, and finally the default value.

For example, ``MYAPP_SLOTS=2`` and ``CRAFT_PARALLEL_POLICY=aggressive`` set the
defaults for an application named ``myapp``; ``--slots=3`` overrides the
configured slot count for that run. Values from configuration are forwarded to
managed builders as app-prefixed environment variables such as ``MYAPP_SLOTS``
and ``MYAPP_PARALLEL_POLICY``. Command-line options are replayed in the managed
build.

Scheduling policy
-----------------

Craft Application passes the selected slot count and policy to craft-parts'
``action_executor``. The single ``--parallel-policy`` value is mapped to both
the overlay policy and the prime policy in craft-parts.

With the default ``conservative`` policy, overlay-touching lifecycle actions act
as barriers and priming a part waits for cross-part staging and priming steps to
finish. This keeps the most conservative ordering.

The ``aggressive`` policy relaxes these ordering constraints. Overlay-touching
actions are still ordered with respect to each other, and each part can prime
as soon as its own staging step completes. This allows more independent work to
overlap while preserving action dependencies and the final result.

If the installed craft-parts version does not support parallel execution, the
application runs lifecycle actions serially even when ``--slots`` is greater
than ``1``.

Slots and build parallelism
---------------------------

``--slots`` is independent of the settings that control parallelism within a
part's build. ``parallel_build_count``, set with
``CRAFT_PARALLEL_BUILD_COUNT`` or ``<APP>_PARALLEL_BUILD_COUNT``, is passed to
craft-parts as ``parallel_build_count`` and controls how many parallel build
jobs a part's build tooling can run. The ``MAX_`` variants
(``CRAFT_MAX_PARALLEL_BUILD_COUNT`` and ``<APP>_MAX_PARALLEL_BUILD_COUNT``) cap
that count at the number of available CPUs; when none of these variables is set,
the CPU count is used.

``--slots`` instead controls how many lifecycle actions (pulling, building,
staging, priming, and so on) can execute at the same time across the parts
lifecycle. Lowering the build count within a part does not limit action slots,
and setting a single slot does not prevent a part's build from using build
parallelism.

Progress output
---------------

In brief mode on a terminal with ANSI escape support, slot progress is
rendered as a pinned block at the bottom of the terminal with one status
line per slot. Craft-parts reserves slot ``0`` for the parent process and
numbers worker slots starting at one, so slot ``0`` is the main
orchestrator row and ``Slot 01`` is worker slot ``1``. The main row shows
``Running the parts lifecycle`` when no parent action is running and the current
parent action otherwise, with no slot label or status glyph, and ends with an
elapsed-time counter while an action is running, for example
``Staging a (12.3s)``. Each worker row shows the most recently dispatched
action for that slot. With older craft-parts versions that do not report
completion, it also shows the latest output line produced by the action. The
row starts with an animated braille spinner while the action is running and
ends with its elapsed time, for example
``⠋ Slot 01: Pulling a (5.2s)``. Rows are ordered by slot number, which
keeps the main row pinned above the worker rows. With a craft-parts version
that reports action completion, Craft Application marks each worker slot as
finished through craft-cli's ``slot_done`` API. The line keeps its last
message and shows a check mark or cross until the slot is reused. When the
lifecycle ends, the block is removed before subsequent messages are displayed.
With older craft-parts versions, all worker slots are marked when the run ends; older
craft-cli versions without ``slot_done`` show no glyphs. The busy spinner is
stopped while the slot block is active so it does not overwrite slot lines. Ephemeral
messages without a slot occupy a temporary line above the block. Permanent
messages print above the block and the block is redrawn below them.

When the output stream is not a terminal, brief mode writes permanent
lines instead of a pinned block: worker lines such as ``Slot 01: Pulling a``
are indented by two spaces, the main row starts at the first column, and
there are no status glyphs or ``<slot N>`` markers. A terminal that does
not support ANSI escape sequences gets the same permanent lines.

Craft-parts prefixes captured parallel action output lines with
``<slot N>``, where slot ``0`` identifies the parent process and slots
``1`` and up identify worker slots. Markers appear only in raw (debug) and
verbose output; brief output uses the slot block or the permanent lines
described above. When craft-parts reports completion, captured worker output is
replayed after the action finishes and recorded in the log rather than changing
a slot that may already be finished or reused. With older craft-parts versions,
brief mode routes worker output lines to the corresponding slot status line;
unmarked output remains a global message above the block. In verbose mode,
which has no slot block,
marked lines are forwarded unchanged so each line keeps its slot
attribution. Legacy negative markers such as ``<slot -1>`` are stripped and
shown as ordinary global lines instead of reaching a slot.

While a parent-process action runs (for example an overlay-touching
action), craft-parts redirects the process's standard descriptors into a
pump that prefixes everything with ``<slot 0>``. Answering those lines
live would echo the terminal's own writes back into the pump, so Craft
Application withholds them instead: in brief mode the main row only
carries orchestrator dispatch messages and slot-0 output is dropped, and
in verbose mode the lines are held back and written out when the parallel
run ends, after the descriptors have been restored.

Slot dispatch updates are not limited to brief mode: verbose output also
receives a slot-tagged progress line with the latest dispatched action for
each slot whenever the installed craft-cli supports slot progress.

If the installed craft-cli version does not support slot progress, Craft
Application falls back to a single progress line beginning with ``<slot N>``
followed by a space for each dispatch. The ``set_slots`` and ``slot_done``
calls are skipped as well when the installed craft-cli predates them.

Failures
--------

When a parallel action fails, craft-parts captures the action's output and
traceback under the lifecycle work directory's ``.parallel-logs`` directory.
Craft Application reports the failure as a lifecycle error and includes the
traceback path and ``.parallel-logs`` directory in the error details and
resolution. Individual ``.out`` and ``.err`` paths for each slot are not
reported separately.

Overriding lifecycle execution
------------------------------

The default ``LifecycleService._exec`` method handles both serial and parallel
execution. Applications that override ``_exec`` to customize lifecycle handling
can continue to use the legacy per-action ``action_executor()`` loop; the new
options are passed to the default implementation without breaking existing
overrides.
