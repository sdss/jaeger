#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2018-09-11
# @Filename: test_utils.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import numpy
import pytest

import jaeger.utils
from jaeger import config
from jaeger.interfaces.message import Message
from jaeger.interfaces.notifier import Notifier
from jaeger.maskbits import (
    BootloaderStatus,
    CommandStatus,
    Maskbit,
    PositionerStatusV4_0,
    PositionerStatusV4_1,
)
from jaeger.utils import utils


@pytest.mark.parametrize(
    "dtype, byteorder, result",
    [
        (numpy.uint32, ">", ">u4"),
        (numpy.uint16, "<", "<u2"),
        (numpy.int16, "big", ">i2"),
        (numpy.int32, "little", "<i4"),
        ("u4", "big", ">u4"),
        ("<u4", ">", "<u4"),
        ("=u4", "little", None),
    ],
)
def test_get_dtype_str(dtype, byteorder, result):
    if result is None:
        with pytest.raises(ValueError):
            jaeger.utils.get_dtype_str(dtype, byteorder=byteorder)
    else:
        assert jaeger.utils.get_dtype_str(dtype, byteorder=byteorder) == result


@pytest.mark.parametrize(
    "value, dtype, byteorder, result",
    [
        (5, numpy.uint32, ">", b"\x00\x00\x00\x05"),
        (5, numpy.uint32, "<", b"\x05\x00\x00\x00"),
        (5, numpy.uint16, ">", b"\x00\x05"),
    ],
)
def test_int_to_bytes(value, dtype, byteorder, result):
    assert jaeger.utils.int_to_bytes(value, dtype=dtype, byteorder=byteorder) == result


@pytest.mark.parametrize(
    "bytes, dtype, byteorder, result",
    [
        (b"\x00\x00\x00\x05", numpy.uint32, ">", 5),
        (b"\x05\x00\x00\x00", numpy.uint32, "<", 5),
        (b"\x00\x05", numpy.uint16, ">", 5),
    ],
)
def test_bytes_to_int(bytes, dtype, byteorder, result):
    assert jaeger.utils.bytes_to_int(bytes, dtype=dtype, byteorder=byteorder) == result


@pytest.mark.parametrize(
    "positioner_id, command_id, result",
    [(5, 17, 1328128), (450, 5, 117969920)],
)
def test_get_identifier(positioner_id, command_id, result):
    assert jaeger.utils.get_identifier(positioner_id, command_id) == result


@pytest.mark.parametrize(
    "identifier, result", [(1315072, (5, 4, 0)), (117969920, (450, 5, 0))]
)
def test_parse_identifier(identifier, result):
    positioner_id, command_id, _uid, response_flag = jaeger.utils.parse_identifier(
        identifier
    )

    assert positioner_id == result[0]
    assert command_id == result[1]
    assert response_flag.value == result[2]


# utils.py


def test_get_dtype_str_invalid_byteorder():
    with pytest.raises(ValueError, match="invalid byteorder"):
        utils.get_dtype_str("u4", byteorder="middle")


def test_motor_steps_to_angle():
    motor_steps = config["positioner"]["motor_steps"]

    assert utils.motor_steps_to_angle(motor_steps, motor_steps / 2) == (360.0, 180.0)
    assert utils.motor_steps_to_angle(360.0, 180.0, inverse=True) == (
        motor_steps,
        motor_steps // 2,
    )

    assert utils.motor_steps_to_angle(100, 50, motor_steps=360) == (100.0, 50.0)
    assert utils.motor_steps_to_angle(90, 45, motor_steps=720, inverse=True) == (
        180,
        90,
    )


def test_get_goto_move_time():
    reduction_ratio = config["positioner"]["reduction_ratio"]
    motor_speed = config["positioner"]["motor_speed"]

    assert utils.get_goto_move_time(0) == 0.25
    assert utils.get_goto_move_time(90) == pytest.approx(
        90 * reduction_ratio / (6.0 * motor_speed) + 0.25
    )

    # A faster speed means a shorter move.
    assert utils.get_goto_move_time(90, speed=2 * motor_speed) < (
        utils.get_goto_move_time(90)
    )


def test_timer(mocker):
    time_mock = mocker.patch.object(utils.time, "time", side_effect=[10.0, 12.5, 15.0])

    with utils.Timer() as timer:
        # Elapsed while running.
        assert timer.elapsed == 2.5

    assert timer.interval == 5.0
    assert timer.elapsed == 5.0
    assert time_mock.call_count == 3


# notifier.py


class QueueBus:
    """A minimal bus that returns messages from a queue."""

    def __init__(self):
        self.queue: asyncio.Queue = asyncio.Queue()

    async def get(self):
        return await self.queue.get()


async def wait_until(condition, timeout: float = 1.0):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.001)


async def test_notifier():
    bus = QueueBus()
    listener1 = AsyncMock()
    listener2 = AsyncMock()

    notifier = Notifier(listeners=[listener1], buses=[bus])  # type: ignore
    notifier.add_listener(listener2)

    assert notifier.buses == [bus]
    assert len(notifier.tasks) == 1

    message = Message(arbitration_id=1, data=b"\x01")
    bus.queue.put_nowait(None)  # None messages are ignored.
    bus.queue.put_nowait(message)

    await wait_until(lambda: listener2.await_count == 1)
    listener1.assert_awaited_once_with(message)
    listener2.assert_awaited_once_with(message)

    notifier.remove_notifier(listener1)
    notifier.remove_notifier(listener1)  # Removing twice does not fail.
    assert notifier.listeners == [listener2]

    bus.queue.put_nowait(message)
    await wait_until(lambda: listener2.await_count == 2)
    assert listener1.await_count == 1

    notifier.stop()
    await asyncio.sleep(0)

    assert notifier.buses == []
    assert all(task.cancelled() for task in notifier.tasks)


async def test_notifier_empty():
    notifier = Notifier()

    assert notifier.listeners == []
    assert notifier.buses == []

    notifier.stop()


# maskbits.py


@pytest.mark.xfail(
    reason="Maskbit.__str__ uses enum._decompose(), which was removed in "
    "Python 3.11, so str() of any Maskbit (used in Positioner.__repr__) raises "
    "AttributeError.",
    strict=True,
)
def test_maskbit_str():
    status = (
        PositionerStatusV4_1.SYSTEM_INITIALIZED | PositionerStatusV4_1.COLLISION_BETA
    )

    assert str(status) == "SYSTEM_INITIALIZED|COLLISION_BETA"


def test_maskbit_bits():
    status = (
        PositionerStatusV4_1.SYSTEM_INITIALIZED | PositionerStatusV4_1.COLLISION_BETA
    )

    assert status.active_bits == [
        PositionerStatusV4_1.SYSTEM_INITIALIZED,
        PositionerStatusV4_1.COLLISION_BETA,
    ]

    assert status.version == "4.1"
    assert PositionerStatusV4_0.SYSTEM_INITIALIZATION.version == "4.0"
    assert BootloaderStatus.BOOTLOADER_INIT.version is None


def test_maskbit_subclass():
    class TestBits(Maskbit):
        A = 1
        B = 2

    assert TestBits(3).active_bits == [TestBits.A, TestBits.B]
    assert TestBits(2).active_bits == [TestBits.B]


@pytest.mark.parametrize(
    "status, is_done, is_running, failed, timed_out",
    [
        (CommandStatus.READY, False, False, False, False),
        (CommandStatus.RUNNING, False, True, False, False),
        (CommandStatus.DONE, True, False, False, False),
        (CommandStatus.TIMEDOUT, True, False, False, True),
        (CommandStatus.FAILED, True, False, True, False),
        (CommandStatus.CANCELLED, True, False, True, False),
    ],
    # Maskbit.__str__ is broken (see test_maskbit_str) so we cannot use the
    # default parameter ids.
    ids=["ready", "running", "done", "timedout", "failed", "cancelled"],
)
def test_command_status(status, is_done, is_running, failed, timed_out):
    assert status.is_done is is_done
    assert status.is_running is is_running
    assert status.failed is failed
    assert status.timed_out is timed_out


@pytest.mark.parametrize("flags", [PositionerStatusV4_1, PositionerStatusV4_0])
def test_positioner_status(flags):
    if flags is PositionerStatusV4_1:
        initialised = flags.SYSTEM_INITIALIZED
        alpha_collision = flags.COLLISION_ALPHA
        beta_collision = flags.COLLISION_BETA
    else:
        initialised = flags.SYSTEM_INITIALIZATION
        alpha_collision = flags.ALPHA_COLLISION
        beta_collision = flags.BETA_COLLISION

    assert initialised.initialised is True
    assert initialised.collision is False

    assert (initialised | alpha_collision).collision is True
    assert beta_collision.collision is True
    assert beta_collision.initialised is False
