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

In brief mode, slot progress is rendered as a pinned block at the bottom of the
terminal with one line per active slot. Lines are ordered by slot number and
show the most recent action dispatched to that slot. A slot line remains visible
until the lifecycle stops or fails; craft-parts reports dispatch events, not
completion events, so the block does not show per-slot completion glyphs.
Ephemeral messages without a slot occupy a temporary line above the block.
Permanent messages print above the block and the block is redrawn below them.

When the output stream is not a terminal, slot updates are written as
permanent lines that start with ``<slot N>`` followed by a space, rather than
as a pinned block. A terminal that does not support ANSI escape sequences
instead gets permanent lines indented by two spaces, without the slot label.

Verbose output also updates the slot block with the last dispatched action for
each slot. Parallel action output is captured by craft-parts and replayed in
plan order, without per-line slot labels. The ``<slot N>`` prefix is available
for in-process output wrapped in a craft-cli slot context, but is not attached
to each replayed line from a forked worker.

If the installed craft-cli version does not support slot progress, Craft
Application falls back to a single progress line beginning with ``<slot N>``
followed by a space for each dispatch.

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
