# 文件说明：限制阻塞模型及只读调用的数量和等待时间，保留在途资源占用。
"""Bound blocking read/model calls without releasing occupied resources early."""
from concurrent.futures import Future, TimeoutError
from contextvars import copy_context
import threading
import time

from app.runtime.concurrency import execution_lease_guard


class CallCapacityExceeded(RuntimeError):
    pass


class BoundedCalls:
    """Timed-out calls keep their slot until they really finish.

    Only use for reads or model inference, never a business write or progress
    commit. Python cannot kill a blocked function; late return values are ignored.
    """
    def __init__(self, capacity=16):
        self.slots = threading.BoundedSemaphore(capacity)

    def run(self, function, timeout, *, heartbeat=None, heartbeat_seconds=10):
        if timeout is not None and timeout <= 0:
            raise TimeoutError("Call deadline exceeded")
        if heartbeat_seconds <= 0:
            raise ValueError('Heartbeat interval must be positive')
        if not self.slots.acquire(blocking=False):
            raise CallCapacityExceeded("Blocking call capacity exhausted")
        result, stopped, context = Future(), threading.Event(), copy_context()
        def invoke():
            try:
                if not result.set_running_or_notify_cancel():
                    return
                with execution_lease_guard(stopped):
                    value = function()
                if not result.cancelled():
                    result.set_result(value)
            except BaseException as exc:
                if not result.cancelled():
                    result.set_exception(exc)
            finally:
                self.slots.release()
        thread = threading.Thread(target=lambda: context.run(invoke), daemon=True, name="agent-read-call")
        try:
            thread.start()
        except BaseException:
            self.slots.release()
            raise
        try:
            if heartbeat is None:
                return result.result(timeout=timeout)
            deadline = None if timeout is None else time.monotonic() + timeout
            while True:
                remaining = heartbeat_seconds if deadline is None else min(heartbeat_seconds, deadline-time.monotonic())
                if remaining <= 0:
                    raise TimeoutError('Call deadline exceeded')
                try:
                    value = result.result(timeout=remaining)
                except TimeoutError:
                    # A provider TimeoutError is different from a polling timeout.
                    if result.done():
                        raise
                    heartbeat()
                    continue
                heartbeat()  # Recheck ownership even when the model finishes between ticks.
                return value
        except BaseException:
            stopped.set()
            result.cancel()
            raise


bounded_calls = BoundedCalls()
