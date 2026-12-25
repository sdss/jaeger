#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_helpers.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
import copy
import enum
import logging
import os
import signal
import warnings
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from jaeger import config
from jaeger.utils import helpers
from jaeger.utils.helpers import (
    AsyncioExecutor,
    AsyncQueue,
    BaseBot,
    Poller,
    PollerList,
    StatusMixIn,
    is_logged,
    run_in_executor,
)


async def wait_until(condition, timeout: float = 1.0):
    """Yields control to the loop until ``condition()`` is true."""

    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.001)


class Status(enum.Flag):
    IDLE = enum.auto()
    MOVING = enum.auto()
    ERROR = enum.auto()


class OtherStatus(enum.Flag):
    ON = enum.auto()
    OFF = enum.auto()


class Device(StatusMixIn[Status]):
    def __init__(self, **kwargs):
        super().__init__(Status, **kwargs)


# AsyncQueue


async def test_async_queue():
    received = []

    queue = AsyncQueue(callback=received.append)
    queue.put_nowait(1)
    queue.put_nowait(2)

    await wait_until(lambda: len(received) == 2)
    assert received == [1, 2]

    queue.watcher.cancel()


async def test_async_queue_no_callback():
    queue = AsyncQueue()
    queue.put_nowait(1)

    await wait_until(queue.empty)

    queue.watcher.cancel()


async def test_async_queue_coroutine_callback():
    received = []

    async def callback(item):
        received.append(item)

    queue = AsyncQueue(callback=callback)

    try:
        queue.put_nowait(1)
        await wait_until(lambda: len(received) == 1, timeout=0.5)
    finally:
        queue.watcher.cancel()


# StatusMixIn


def test_status_mixin_callbacks():
    cb1 = MagicMock()
    cb2 = MagicMock()

    device = Device(initial_status=Status.IDLE, callback_func=cb1, call_now=True)
    cb1.assert_called_once()

    device.add_callback(cb2)
    device.status = Status.MOVING

    assert device.status == Status.MOVING
    assert cb1.call_count == 2
    assert cb2.call_count == 1

    # Setting the same status does not call the callbacks.
    device.status = Status.MOVING
    assert cb1.call_count == 2

    device.remove_callback(cb1)
    device.status = Status.IDLE | Status.ERROR

    assert device.status == Status.IDLE | Status.ERROR
    assert cb1.call_count == 2
    assert cb2.call_count == 2


def test_status_mixin_no_status():
    device = Device()

    with pytest.raises(ValueError, match="status not set"):
        _ = device.status


def test_status_mixin_flags():
    device = Device(initial_status=Status.IDLE)
    assert device.flags is Status

    device.flags = OtherStatus  # type: ignore

    assert device.flags is OtherStatus
    with pytest.raises(ValueError):
        _ = device.status

    device.status = OtherStatus.ON
    assert device.status is OtherStatus.ON


async def test_status_mixin_wait_for_status():
    device = Device(initial_status=Status.IDLE)

    # Returns immediately if the status already matches.
    await device.wait_for_status(Status.IDLE)
    assert device.watcher is None

    task = asyncio.create_task(device.wait_for_status(Status.ERROR))

    await wait_until(lambda: device.watcher is not None)
    device.status = Status.MOVING
    await asyncio.sleep(0.001)
    assert not task.done()

    device.status = Status.ERROR
    await asyncio.wait_for(task, 1)

    assert device.watcher is None


# Poller


async def test_poller_sync_callback():
    callback = MagicMock()
    poller = Poller("test", callback, delay=0.001)

    assert poller.running is False

    assert poller.start() is poller
    assert poller.running is True

    # Starting again does nothing.
    task = poller._task
    poller.start()
    assert poller._task is task

    await wait_until(lambda: callback.call_count >= 3)

    await poller.stop()
    assert poller.running is False

    # Stopping a stopped poller is a no-op.
    await poller.stop()


async def test_poller_async_callback():
    callback = AsyncMock()
    poller = Poller("test", callback, delay=0.001)

    poller.start()
    await wait_until(lambda: callback.await_count >= 2)
    await poller.stop()


async def test_poller_callback_fails():
    loop = asyncio.get_running_loop()

    handler = MagicMock()
    loop.set_exception_handler(handler)

    callback = MagicMock(side_effect=[ValueError("bad"), None, None])
    poller = Poller("test", callback, delay=0.001)

    try:
        poller.start()
        await wait_until(lambda: callback.call_count >= 3)
        await poller.stop()
    finally:
        loop.set_exception_handler(None)

    handler.assert_called_once()
    context = handler.call_args.args[1]
    assert context["message"] == "failed running callback"
    assert isinstance(context["exception"], ValueError)


async def test_poller_not_started():
    poller = Poller("test", MagicMock())

    with pytest.raises(RuntimeError, match="Task is not running"):
        await poller.poller()


async def test_poller_set_delay():
    poller = Poller("test", MagicMock(), delay=5)

    # Not running, does nothing.
    await poller.set_delay(1)
    assert poller.delay == 5

    poller.start()

    # Same delay, does nothing.
    await poller.set_delay(5)
    assert poller.delay == 5

    await poller.set_delay(1)
    assert poller.delay == 1

    # Restores the original delay.
    await poller.set_delay()
    assert poller.delay == 5

    task = poller._task
    await poller.set_delay(2, immediate=True)

    assert poller.delay == 2
    assert poller.running
    assert poller._task is not task
    assert task is not None and task.cancelled()

    await poller.stop()


async def test_poller_start_delay():
    poller = Poller("test", MagicMock(), delay=5)

    poller.start(delay=2)
    assert poller.delay == 2
    await poller.stop()

    poller.start()
    assert poller.delay == 5
    await poller.stop()


@pytest.mark.parametrize("is_async", [False, True])
async def test_poller_call_now(is_async: bool):
    callback = AsyncMock() if is_async else MagicMock()
    poller = Poller("test", callback, delay=10)

    # Not running.
    await poller.call_now()
    assert callback.call_count == 1
    assert poller.running is False

    poller.start(delay=20)
    await wait_until(lambda: callback.call_count == 2)

    await poller.call_now()
    assert callback.call_count == 3

    # The poller is restarted with the same delay.
    assert poller.running is True
    assert poller.delay == 20

    await poller.stop()


# PollerList


@pytest.fixture()
def pollers():
    return PollerList(
        [
            Poller("status", MagicMock(), delay=1),
            Poller("position", MagicMock(), delay=2),
        ]
    )


def test_poller_list(pollers: PollerList):
    assert pollers.names == ["status", "position"]

    assert pollers.status is pollers[0]
    assert pollers["position"] is pollers[1]
    assert pollers[0].name == "status"

    pollers.append(Poller("other", MagicMock()))
    assert pollers.names == ["status", "position", "other"]


def test_poller_list_empty():
    pollers = PollerList()

    assert len(pollers) == 0
    assert pollers.running is False


def test_poller_list_repeated_names():
    with pytest.raises(AssertionError):
        PollerList([Poller("status", MagicMock()), Poller("status", MagicMock())])


def test_poller_list_append_bad(pollers: PollerList):
    with pytest.raises(AssertionError):
        pollers.append("not a poller")

    with pytest.raises(ValueError, match="already in the list"):
        pollers.append(Poller("status", MagicMock()))


def test_poller_list_missing_attribute(pollers: PollerList):
    assert getattr(pollers, "missing", None) is None
    assert hasattr(pollers, "missing") is False

    with pytest.raises(AttributeError):
        _ = pollers.missing
    assert copy.copy(pollers).names == pollers.names


async def test_poller_list_start_stop(pollers: PollerList):
    assert pollers.running is False

    pollers.start()
    assert pollers.running is True
    assert [poller.delay for poller in pollers] == [1, 2]

    await pollers.set_delay(0.5)
    assert [poller.delay for poller in pollers] == [0.5, 0.5]

    await pollers.set_delay()
    assert [poller.delay for poller in pollers] == [1, 2]

    await pollers.stop()
    assert pollers.running is False

    pollers.start(delay=3)
    assert [poller.delay for poller in pollers] == [3, 3]

    await pollers.stop()


# Executors


def _add(a, b, warn=False):
    if warn:
        warnings.warn("a warning from the executor", UserWarning)
    return a + b


async def test_asyncio_executor():
    executor = AsyncioExecutor()

    async def coro(value):
        await asyncio.sleep(0)
        return value * 2

    try:
        future = executor.submit(coro, 21)
        assert future.result(timeout=1) == 42
    finally:
        executor.shutdown()

    assert not executor._thread.is_alive()


async def test_run_in_executor_thread():
    assert await run_in_executor(_add, 1, b=2) == 3


async def test_run_in_executor_process():
    assert await run_in_executor(abs, -3, executor="process") == 3


async def test_run_in_executor_catch_warnings():
    with pytest.warns(UserWarning, match="a warning from the executor"):
        result = await run_in_executor(_add, 1, 2, warn=True, catch_warnings=True)

    assert result == 3


def _get_speed():
    """Returns a configuration value. Runs in a different process."""

    return os.getpid(), config["kaiju"]["speed"]


async def test_run_in_executor_process_reused(monkeypatch: pytest.MonkeyPatch):
    """The process is reused but always uses the current configuration."""

    speed = config["kaiju"]["speed"]
    pid, worker_speed = await run_in_executor(_get_speed, executor="process")

    assert pid != os.getpid()
    assert worker_speed == speed

    monkeypatch.setitem(config["kaiju"], "speed", speed + 1)
    result = await run_in_executor(_get_speed, executor="process")

    assert result == (pid, speed + 1)


async def test_run_in_executor_process_exception():
    """An error in the function does not affect the pool."""

    pool = helpers.get_process_pool()

    with pytest.raises(TypeError):
        await run_in_executor(abs, "a", executor="process")

    assert helpers.get_process_pool() is pool
    assert await run_in_executor(abs, -1, executor="process") == 1


async def test_run_in_executor_process_killed():
    """If a process dies the function runs again in a new pool."""

    pid = await run_in_executor(os.getpid, executor="process")
    assert pid is not None
    pool = helpers.get_process_pool()

    os.kill(pid, signal.SIGKILL)

    new_pid = await run_in_executor(os.getpid, executor="process")
    assert new_pid != pid
    assert helpers.get_process_pool() is not pool


async def test_run_in_executor_process_dies_twice(monkeypatch: pytest.MonkeyPatch):
    """A function that always kills the process is retried only once."""

    pools = []

    class FakePool:
        def __init__(self, *args, **kwargs):
            pools.append(self)
            self.shutdown = MagicMock()

        def submit(self, *args):
            raise BrokenProcessPool("The process died.")

    monkeypatch.setattr(helpers, "_PROCESS_POOL", None)
    monkeypatch.setattr(helpers, "ProcessPoolExecutor", FakePool)

    with pytest.raises(BrokenProcessPool):
        await run_in_executor(abs, -1, executor="process")

    assert len(pools) == 2
    for pool in pools:
        pool.shutdown.assert_called_once_with(wait=False)

    assert helpers._PROCESS_POOL is None


def test_shutdown_process_pool(monkeypatch: pytest.MonkeyPatch):
    pool = MagicMock()
    monkeypatch.setattr(helpers, "_PROCESS_POOL", pool)

    # Another function already replaced the pool.
    helpers.shutdown_process_pool(MagicMock())
    pool.shutdown.assert_not_called()
    assert helpers.get_process_pool() is pool

    helpers.shutdown_process_pool()
    pool.shutdown.assert_called_once_with(wait=False)

    # Nothing to do.
    helpers.shutdown_process_pool()
    pool.shutdown.assert_called_once()


def test_run_in_worker_config(monkeypatch: pytest.MonkeyPatch):
    worker_config = {"kaiju": {"speed": 1}}
    monkeypatch.setattr(helpers, "config", worker_config)

    new_config = {"kaiju": {"speed": 2}, "fps": {}}
    assert helpers._run_in_worker(new_config, lambda: 5) == 5
    assert worker_config == new_config


async def test_run_in_executor_does_not_wait_shutdown(mocker):
    """Waiting for the thread to exit would block the event loop."""

    shutdown = mocker.spy(ThreadPoolExecutor, "shutdown")

    with pytest.raises(TypeError):
        await run_in_executor(abs, "a")

    assert shutdown.call_args.kwargs == {"wait": False}


def test_is_logged():
    parent = logging.getLogger("jaeger_test_is_logged")
    parent.addHandler(logging.NullHandler(level=logging.DEBUG))

    logger = logging.getLogger("jaeger_test_is_logged.child")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    assert not is_logged(logger, logging.ERROR)

    logger.addHandler(logging.NullHandler(level=logging.ERROR))
    assert is_logged(logger, logging.ERROR)
    assert not is_logged(logger, logging.DEBUG)

    logger.propagate = True
    assert is_logged(logger, logging.DEBUG)

    logger.setLevel(logging.INFO)
    assert not is_logged(logger, logging.DEBUG)


async def test_run_in_executor_bad_executor():
    with pytest.raises(ValueError, match="Invalid executor name"):
        await run_in_executor(_add, 1, 2, executor="bad")


# BaseBot


class LoopBot(BaseBot):
    def __init__(self, fps):
        super().__init__(fps)
        self.iterations = 0

    async def _loop(self):
        while True:
            self.iterations += 1
            await asyncio.sleep(0.001)


@pytest.fixture()
def fps():
    return SimpleNamespace(ieb=None)


async def test_base_bot_not_implemented(fps):
    bot = BaseBot(fps)

    assert bot.ieb is None
    assert bot.actor is None

    with pytest.raises(NotImplementedError):
        await bot._loop()


async def test_base_bot_start_stop(fps):
    bot = LoopBot(fps)

    await bot.start(delay=0.001)
    await wait_until(lambda: bot.iterations >= 2)

    task = bot._task
    await bot.stop()

    assert task is not None and task.done()


async def test_base_bot_restart(fps, mocker):
    bot = LoopBot(fps)
    await bot.start()

    task = bot._task

    start = mocker.patch.object(bot, "start", AsyncMock())
    await bot.restart()

    assert task is not None and task.done()
    start.assert_awaited_once_with(delay=1)


@pytest.mark.parametrize(
    "message, level, code, output",
    [
        ("debug message", logging.DEBUG, "d", {"text": "debug message"}),
        ("info message", logging.INFO, "i", {"text": "info message"}),
        ("warning message", logging.WARNING, None, None),
        ("error message", logging.ERROR, None, None),
        ({"key": 1}, logging.DEBUG, "d", {"key": 1}),
        ({"key": 1}, logging.INFO, "i", {"key": 1}),
        ({"key": 1}, logging.WARNING, "w", {"key": 1}),
        ({"key": 1}, logging.ERROR, "e", {"key": 1}),
        ({"key": 1}, logging.CRITICAL, "w", {"key": 1}),
    ],
)
def test_base_bot_notify(fps, mocker, message, level, code, output):
    log = mocker.patch("jaeger.utils.helpers.log")

    bot = BaseBot(fps)
    actor = MagicMock()
    bot.set_actor(actor)

    bot.notify(message, level=level)

    if isinstance(message, str):
        log.log.assert_called_once_with(level, message)
    else:
        log.log.assert_not_called()

    if code is None:
        # Warnings and errors are output to the actor by the log handler.
        actor.write.assert_not_called()
    else:
        actor.write.assert_called_once_with(code, message=output)


def test_base_bot_notify_no_actor(fps, mocker):
    log = mocker.patch("jaeger.utils.helpers.log")

    bot = BaseBot(fps)
    bot.notify("hello", level=logging.INFO)
    bot.notify({"key": 1})

    log.log.assert_called_once_with(logging.INFO, "hello")
