# 文件说明：spawn 子进程的轻量入口，避免子进程重载整个测试模块树。
"""Child-process entrypoints for the ``spawn`` concurrency tests.

On Windows a ``spawn`` worker imports the module that defines its target before
it can run it. When that target lives in a test module, the child inherits the
whole import graph of that module — pytest, and in one case a dozen sibling test
modules. Under the memory pressure of a full-suite run that import is what dies,
and the parent only sees ``BrokenProcessPool``, which names the pool instead of
the real cause.

Keeping the entrypoints here means a child imports this module plus the runtime
code it actually needs. Nothing here may import pytest or another test module:
that would put the cost straight back.
"""

from __future__ import annotations


def publish_reply(dsn):
    """Publish one reply from a separate process; exactly one must win."""
    from app.support.store import SupportStore
    from app.tasks.replies import ReplyCoordinator

    return ReplyCoordinator(SupportStore(dsn), "alice").publish("s")


def reserve_run(args):
    """Try to reserve an execution slot from a separate process."""
    from app.support.store import SupportError, SupportStore
    from app.tasks.execution_models import TaskExecutionInput
    from app.tasks.execution_store import TaskRuns

    dsn, request = args
    try:
        return TaskRuns(SupportStore(dsn), "alice").begin(TaskExecutionInput.model_validate(request))[0] is not None
    except SupportError:
        return False


def update_details(args):
    """Apply one versioned update from a separate process."""
    from app.support.store import SupportStore
    from app.tasks.repository import TaskRepository, VersionConflict

    dsn, task_id, version, index = args
    try:
        TaskRepository(SupportStore(dsn), "alice").update(
            task_id,
            "s2",
            expected_version=version,
            change_id=f"process-{index}",
            source={"kind": "message", "session_id": "s1", "sequence": 1},
            patch={"details": {"quantity": index + 1}},
        )
        return True
    except VersionConflict:
        return False


def record_observations(args):
    """Write interaction events from a separate process."""
    from app.config.settings import settings
    from app.observability import interactions as traces
    from app.support.store import SupportStore

    dsn, directory, index = args
    settings.observability_enabled = settings.interaction_trace_enabled = True
    settings.observability_log_dir = directory
    store = SupportStore(dsn)
    for step in range(4):
        traces.record("process.step", store=store, session_id="s", output={"process": index, "step": step})


def claim_external_read(args):
    """Claim one external read from a separate process."""
    from app.support.store import SupportStore
    from app.tasks.external_progress import ExternalProgress

    dsn, task_id = args
    return ExternalProgress(SupportStore(dsn)).claim(task_id, "alice") is not None
