#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2018-09-14
# @Filename: helpers.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
import concurrent.futures
import enum
import inspect
import logging
import multiprocessing
import multiprocessing.connection
import os
import signal
import warnings
from collections.abc import Callable
from concurrent.futures import Executor, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import suppress
from functools import partial
from threading import Thread

from typing import TYPE_CHECKING, Any, TypeVar

from jaeger import config, log


if TYPE_CHECKING:
    from jaeger.actor import JaegerActor
    from jaeger.fps import FPS


__all__ = [
    "AsyncQueue",
    "AsyncioExecutor",
    "BaseBot",
    "Poller",
    "PollerList",
    "StatusMixIn",
    "is_logged",
    "run_in_executor",
]


def is_logged(logger: logging.Logger, level: int) -> bool:
    """Checks if any handler of a logger would output a message with a given level.

    The ``jaeger`` loggers accept all the messages and it is their handlers that
    filter them by level, so ``logger.isEnabledFor()`` is always `True`. Use this
    function to avoid formatting messages that will be discarded in code that runs
    many times, for example once per CAN message.

    """

    if not logger.isEnabledFor(level):
        return False

    current: logging.Logger | None = logger
    while current is not None:
        if any(level >= handler.level for handler in current.handlers):
            return True
        current = current.parent if current.propagate else None

    return False


class AsyncQueue(asyncio.Queue):
    """Provides an `asyncio.Queue` object with a watcher.

    Parameters
    ----------
    callback
        A function to call when a new item is received from the queue. It can
        be a coroutine.

    """

    def __init__(self, callback: Callable | None = None):
        async def process_queue():
            """Waits for the next item and sends it to the cb function."""

            loop = asyncio.get_running_loop()
            while True:
                item = await self.get()
                if callback:
                    if inspect.iscoroutinefunction(callback):
                        asyncio.run_coroutine_threadsafe(callback(item), loop)
                    else:
                        loop.call_soon_threadsafe(callback, item)

        super().__init__()

        self.watcher = asyncio.create_task(process_queue())


Status_co = TypeVar("Status_co", bound=enum.Enum)


class StatusMixIn[Status_co: enum.Enum]:
    """A mixin that provides status tracking with callbacks.

    Provides a status property that executes a list of callbacks when
    the status changes.

    Parameters
    ----------
    maskbit_flags
        A class containing the available statuses as a series of maskbit
        flags. Usually as subclass of `enum.Flag`.
    initial_status
        The initial status.
    callback_func
        The function to call if the status changes.
    call_now
        Whether the callback function should be called when initialising.

    Attributes
    ----------
    callbacks
        A list of the callback functions to call.

    """

    def __init__(
        self,
        maskbit_flags: type[Status_co],
        initial_status: Status_co | None = None,
        callback_func: Callable | None = None,
        call_now: bool = False,
    ):
        self._flags = maskbit_flags
        self.callbacks = []
        self._status: Status_co | None = initial_status
        self.watcher = None

        if callback_func is not None:
            self.callbacks.append(callback_func)

        if call_now is True:
            self.do_callbacks()

    def add_callback(self, cb: Callable):
        """Adds a callback."""

        self.callbacks.append(cb)

    def remove_callback(self, cb: Callable):
        """Removes a callback."""

        self.callbacks.remove(cb)

    def do_callbacks(self):
        """Calls functions in ``callbacks``."""

        assert hasattr(self, "callbacks"), (
            "missing callbacks attribute. Did you call __init__()?"
        )

        for func in self.callbacks:
            func()

    @property
    def status(self) -> Status_co:
        """Returns the status."""

        if self._status is None:
            raise ValueError("status not set.")

        return self._status

    @status.setter
    def status(self, value: Status_co):
        """Sets the status."""

        if value != self._status:
            self._status = self.flags(value)
            self.do_callbacks()
            if self.watcher is not None:
                self.watcher.set()

    @property
    def flags(self):
        """Gets the flags associated to this status."""

        return self._flags

    @flags.setter
    def flags(self, value: type[Status_co]):
        """Sets the flags associated to this status."""

        self._flags = value
        self._status = None

    async def wait_for_status(self, value):
        """Awaits until the status matches ``value``."""

        if self.status == value:
            return

        self.watcher = asyncio.Event()

        while self.status != value:
            await self.watcher.wait()
            if self.watcher is not None:
                self.watcher.clear()

        self.watcher = None


class PollerList(list):
    """A list of `.Poller` to be managed jointly."""

    def __init__(self, pollers=None):
        if pollers is None:
            pollers = []
        names = [poller.name for poller in pollers]
        assert len(names) == len(set(names)), "repeated names in poller list."

        list.__init__(self, pollers)

    @property
    def names(self):
        """List the poller names."""

        return [poller.name for poller in self]

    def append(self, poller):
        """Adds a poller."""

        assert isinstance(poller, Poller), "not a poller."

        names = [pp.name for pp in self]
        if poller.name in names:
            raise ValueError(
                f"a poller with name {poller.name} is already in the list."
            )

        list.append(self, poller)

    def __getattr__(self, name):
        """Gets a poller by its name."""

        for poller in self:
            if name == poller.name:
                return poller

        raise AttributeError(
            f"{self.__class__.__name__!r} object has no attribute {name!r}"
        )

    def __getitem__(self, item):
        """Gets the poller by name."""

        if isinstance(item, str):
            return self.__getattr__(item)

        return list.__getitem__(self, item)

    async def set_delay(self, delay=None, immediate=False):
        """Sets the delay for all the pollers.

        Parameters
        ----------
        delay : float
            The delay between calls to the callback. If `None`, restores the
            original delay.
        immediate : bool
            If `True`, stops the currently running tasks and sets the
            new delay. Otherwise waits for the current tasks to complete.

        """

        delay_coros = [
            poller.set_delay(delay=delay, immediate=immediate) for poller in self
        ]
        await asyncio.gather(*delay_coros)

    def start(self, delay=None):
        """Starts all the pollers.

        Parameters
        ----------
        delay : float
            The delay between calls to the callback. If not specified,
            uses the default delays for each poller.

        """

        for poller in self:
            poller.start(delay=delay)

    async def stop(self):
        """Cancels all the poller."""

        stop_coros = [poller.stop() for poller in self]
        await asyncio.gather(*stop_coros)

    @property
    def running(self):
        """Returns `True` if at least one poller is running."""

        return any(poller.running for poller in self)


class Poller:
    """A task that runs a callback periodically.

    Parameters
    ----------
    name : str
        The name of the poller.
    callback : function or coroutine
        A function or coroutine to call periodically.
    delay : float
        Initial delay between calls to the callback.

    """

    def __init__(self, name, callback, delay=1.0):
        self.name = name
        self.callback = callback

        self._orig_delay = delay
        self.delay = delay

        # Create two tasks, one for the sleep timer and another for the poller
        # itself. We do this because we want to be able to cancell the sleep
        # coroutine if we are going to change the delay.
        self._sleep_task = None
        self._task = None

    async def poller(self):
        """The polling loop."""

        if self._task is None:
            raise RuntimeError("Task is not running.")

        while True:
            try:
                if inspect.iscoroutinefunction(self.callback):
                    await self.callback()
                else:
                    self.callback()
            except Exception as ee:
                if ee.__class__ == asyncio.CancelledError:
                    raise
                if not self._task.cancelled():
                    asyncio.get_running_loop().call_exception_handler(
                        {"message": "failed running callback", "exception": ee}
                    )

            self._sleep_task = asyncio.create_task(asyncio.sleep(self.delay))

            await self._sleep_task

    async def set_delay(self, delay=None, immediate=False):
        """Sets the delay for polling.

        Parameters
        ----------
        delay : float
            The delay between calls to the callback. If `None`, restores the
            original delay.
        immediate : bool
            If `True`, stops the currently running task and sets the
            new delay. Otherwise waits for the current task to complete.

        """

        # Only change delay if the difference is significant.
        if delay and abs(self.delay - delay) < 1e-6:
            return

        if not self.running:
            return

        if immediate:
            await self.stop()
            self.start(delay)
        else:
            self.delay = delay or self._orig_delay

    def start(self, delay=None):
        """Starts the poller.

        Parameters
        ----------
        delay : float
            The delay between calls to the callback. If not specified,
            restores the original delay used when the class was instantiated.

        """

        self.delay = delay or self._orig_delay

        if self.running:
            return

        self._task = asyncio.create_task(self.poller())

        return self

    async def stop(self):
        """Cancel the poller."""

        if self._task is None or not self.running:
            return

        self._task.cancel()

        with suppress(asyncio.CancelledError):
            if self._task is not None:
                await self._task

    async def call_now(self):
        """Calls the callback immediately."""

        restart = False
        delay = self.delay
        if self.running:
            await self.stop()
            restart = True

        if inspect.iscoroutinefunction(self.callback):
            await asyncio.create_task(self.callback())
        else:
            self.callback()

        if restart:
            self.start(delay=delay)

    @property
    def running(self):
        """Returns `True` if the poller is running."""

        return bool(self._task and not self._task.cancelled())


class AsyncioExecutor(Executor):
    """An executor to run coroutines from a normal function.

    Copied from http://bit.ly/2IYmqzN.

    To use, do ::

        with AsyncioExecutor() as executor:
            future = executor.submit(asyncio.sleep, 1)

    """

    def __init__(self):
        self._loop = asyncio.new_event_loop()
        self._thread = Thread(target=self._target)
        self._thread.start()

    def _target(self):
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def submit(self, fn, *args, **kwargs):
        """Submit a coroutine to the executor."""

        coro = fn(*args, **kwargs)
        return asyncio.run_coroutine_threadsafe(coro, self._loop)

    def shutdown(self, wait=True, *, cancel_futures=False):
        self._loop.call_soon_threadsafe(self._loop.stop)
        if wait:
            self._thread.join()


#: Maximum number of processes in the pool used by `.run_in_executor`. The processes
#: are created when needed. Two are enough to plan a trajectory while a snapshot is
#: being created. Be careful when increasing this value: after generating paths for
#: the full array kaiju keeps ~2 GB of memory allocated in each process.
MAX_PROCESS_WORKERS = 2

_PROCESS_POOL: ProcessPoolExecutor | None = None


def _exit_with_parent():  # pragma: no cover (runs in the worker process)
    """Waits until the parent process exits and terminates this process."""

    parent = multiprocessing.parent_process()
    if parent is not None:
        multiprocessing.connection.wait([parent.sentinel])
        os._exit(1)


def _initialise_worker():  # pragma: no cover (runs in the worker process)
    """Initialises a process in the pool."""

    # Exit silently with Ctrl+C.
    signal.signal(signal.SIGINT, signal.SIG_DFL)

    # The pool is stopped when jaeger exits, but not if it is killed.
    Thread(target=_exit_with_parent, daemon=True).start()


def _run_in_worker(worker_config: dict[str, Any], fn: Callable):
    """Runs a function in a worker process with the configuration of the parent."""

    # The worker loads the default configuration when jaeger is imported. Replace it
    # with the current one, which may have been loaded from a different file or
    # modified since the worker was created.
    if config != worker_config:
        config.clear()
        config.update(worker_config)

    return fn()


def get_process_pool() -> ProcessPoolExecutor:
    """Returns the process pool used by `.run_in_executor`, creating it if needed.

    The processes are reused because starting one requires importing ``jaeger``, which
    takes longer than some of the functions that run in them. They are spawned, and
    not forked, so that they do not keep open copies of the sockets of the main
    process (CAN network, database, actor) after those have been closed.

    On macOS, kaiju paths generated with the same seed can differ if the process has
    already generated others, because the seed does not reset the random number generator
    that ``std::random_shuffle`` uses there. The paths are equally valid. This does not
    happen on Linux.

    """

    global _PROCESS_POOL

    if _PROCESS_POOL is None:
        _PROCESS_POOL = ProcessPoolExecutor(
            max_workers=MAX_PROCESS_WORKERS,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=_initialise_worker,
        )

    return _PROCESS_POOL


def shutdown_process_pool(pool: ProcessPoolExecutor | None = None):
    """Shuts down the process pool without waiting for the processes to exit.

    A new pool will be created the next time that it is needed. If ``pool`` is passed,
    does nothing unless that is still the current pool.

    """

    global _PROCESS_POOL

    if _PROCESS_POOL is None or (pool is not None and pool is not _PROCESS_POOL):
        return

    _PROCESS_POOL.shutdown(wait=False)
    _PROCESS_POOL = None


async def _run_in_thread(fn: Callable):
    """Runs a function in a new thread."""

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        return await asyncio.get_running_loop().run_in_executor(pool, fn)
    finally:
        # Do not block the event loop waiting for the thread to exit.
        pool.shutdown(wait=False)


async def _run_in_process(fn: Callable, is_retry: bool = False):
    """Runs a function in the process pool. Retries once if a process has died."""

    loop = asyncio.get_running_loop()
    pool = get_process_pool()

    try:
        return await loop.run_in_executor(pool, _run_in_worker, dict(config), fn)
    except BrokenProcessPool:
        # The pool cannot be used anymore.
        shutdown_process_pool(pool)
        if is_retry:
            raise

    log.warning("A process in the pool died unexpectedly. Retrying.")
    return await _run_in_process(fn, is_retry=True)


async def run_in_executor(fn, *args, catch_warnings=False, executor="thread", **kwargs):
    """Runs a function in an executor.

    In addition to streamlining the use of the executor, this function
    catches any warning issued during the execution and reissues them
    after the executor is done. This is important when using the
    actor log handler since inside the executor there is no loop that
    CLU can use to output the warnings.

    In general, note that the function must not try to do anything with
    the actor since they run on different loops.

    With ``executor="process"`` the function runs in a pool of processes that are
    reused. The function and its arguments must be picklable, and the function cannot
    depend on the state of the main process, except for the configuration. If the
    process dies the function is run again once, so it must be safe to repeat.

    """

    fn = partial(fn, *args, **kwargs)

    if executor == "thread":
        run = _run_in_thread
    elif executor == "process":
        run = _run_in_process
    else:
        raise ValueError("Invalid executor name.")

    if catch_warnings:
        with warnings.catch_warnings(record=True) as records:
            result = await run(fn)

        for ww in records:
            warnings.warn(ww.message, ww.category)

    else:
        result = await run(fn)

    return result


class BaseBot:
    """A class that monitors a subsystem."""

    def __init__(self, fps: FPS):
        self.fps = fps
        self.ieb = fps.ieb

        self.actor: JaegerActor | None = None

        self._task: asyncio.Task | None = None

    def set_actor(self, actor: JaegerActor):
        self.actor = actor

    async def start(self, delay: float | bool = False):
        """Stars the monitoring loop."""

        await self.stop()

        if delay is not False and delay > 0:
            await asyncio.sleep(delay)

        self._task = asyncio.create_task(self._loop())

    async def stop(self):
        """Stops the monitoring loop."""

        if self._task:
            with suppress(asyncio.CancelledError):
                self._task.cancel()
                await self._task

    async def restart(self):
        """Restarts the loop."""

        await self.stop()
        await self.start(delay=1)

    async def _loop(self):
        raise NotImplementedError()

    def notify(self, message: str | dict, level=logging.WARNING):
        """Logs a message and outputs it to the actor."""

        if isinstance(message, str):
            log.log(level, message)

            # No need to output to actor as well if this is a warning or above
            # because the ActorHandler already does it and we get duplicate messages.
            if level >= logging.WARNING:
                return

        if self.actor:
            message_code: str = "w"
            if level == logging.DEBUG:
                message_code = "d"
            elif level == logging.INFO:
                message_code = "i"
            elif level == logging.WARNING:
                message_code = "w"
            elif level == logging.ERROR:
                message_code = "e"

            if isinstance(message, str):
                message = {"text": message}

            self.actor.write(message_code, message=message)
