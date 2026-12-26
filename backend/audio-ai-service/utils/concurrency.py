"""Run blocking pipeline work from async endpoints without blocking the event loop"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional

from config import settings

_executor = ThreadPoolExecutor(
    max_workers=max(1, settings.AUDIO_MAX_CONCURRENT_JOBS),
    thread_name_prefix="audio-job"
)


async def run_blocking(job: Callable, timeout: Optional[float] = None,
                       on_timeout: Optional[Callable] = None):
    """
    Run job() in the bounded job pool and await its result.

    The timeout counts from when the job starts, not while it waits for a slot.
    A thread cannot be killed: after on_timeout() is returned the job still runs
    to completion and keeps its slot until then.
    """
    loop = asyncio.get_running_loop()
    started = asyncio.Event()

    def run():
        loop.call_soon_threadsafe(started.set)
        return job()

    future = loop.run_in_executor(_executor, run)
    await started.wait()
    done, _ = await asyncio.wait({future}, timeout=timeout)
    if not done:
        return on_timeout()
    return future.result()
