"""Show blocking Qt dialogs from asyncio code without killing other tasks."""
from __future__ import annotations

import asyncio


async def run_modal(show, *args, **kwargs):
    """Await a blocking dialog call such as ``QFileDialog.getSaveFileName``.

    Such a call spins a nested Qt event loop. Made directly in a coroutine, that
    loop runs inside the current task's step, where asyncio refuses to resume any
    other task ("Cannot enter into task ... while another task ... is being
    executed"). The refused wakeup is lost and that task, e.g. the PRU polling
    loop, never runs again. Called from a plain callback, no task is on the stack.
    """
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def run():
        if future.done():  # The caller was cancelled before the dialog opened.
            return
        try:
            result = show(*args, **kwargs)
        except Exception as exc:
            if not future.done():
                future.set_exception(exc)
        else:
            if not future.done():
                future.set_result(result)

    loop.call_soon(run)
    return await future
