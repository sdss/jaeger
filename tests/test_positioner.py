#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2019-11-24
# @Filename: test_positioner.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from jaeger import config, maskbits
from jaeger.commands import CommandID
from jaeger.commands.status import GetActualPosition
from jaeger.exceptions import JaegerError, JaegerUserWarning, PositionerError
from jaeger.maskbits import BootloaderStatus, PositionerStatus, ResponseCode
from jaeger.positioner import Positioner


# Need to mark all tests with positioners to make sure they are created,
# and with asyncio to allow execution of coroutines.
pytestmark = [pytest.mark.usefixtures("vpositioners"), pytest.mark.asyncio]


async def test_get_position(vfps, vpositioners):
    vpositioners[1].position = (90, 90)

    await vfps.initialise()
    await asyncio.sleep(0.1)

    assert vfps[1].position == (90.0, 90.0)

    vpositioners[1].position = (180, 180)

    await vfps[1].update_position()

    assert vfps[1].position == (180.0, 180.0)


async def test_get_bus(vfps):
    pos = vfps[1]
    assert pos.get_bus() == (0, None)


async def test_bus_multibus(vfps):
    vfps.can.multibus = True
    vfps.positioner_to_bus[1] = (vfps.can.interfaces[0], None)

    pos = vfps[1]
    assert pos.get_bus() == (0, None)


async def test_bus_no_fps(vfps):
    pos = vfps[1]
    pos.fps = None

    with pytest.raises(PositionerError):
        pos.get_bus()


async def test_home_moving(vfps):
    pos = vfps[1]
    pos.status = PositionerStatus.ESTIMATED_POSITION  # Just not DISPLACEMENT_COMPLETED

    with pytest.raises(PositionerError):
        await pos.home()


async def test_home_no_fps(vfps):
    pos = vfps[1]
    pos.fps = None

    with pytest.raises(PositionerError):
        await pos.home()


@pytest.mark.parametrize("motor", ["alpha", "beta", "both"])
@pytest.mark.parametrize("loop", ["open", "closed"])
@pytest.mark.parametrize("collisions", [True, False])
async def test_set_loop(vfps, motor, loop, collisions):
    pos = vfps[1]
    assert (await pos.set_loop(motor=motor, loop=loop, collisions=collisions)) is True


@pytest.mark.parametrize("mode", [True, False])
@pytest.mark.parametrize("alpha", [True, False])
@pytest.mark.parametrize("beta", [True, False])
async def test_set_precise_move(vfps, mode, alpha, beta):
    pos = vfps[1]

    if alpha or beta:
        assert (await pos.set_precise_move(mode, alpha, beta)) is True
    else:
        with pytest.raises(PositionerError):
            await pos.set_precise_move(mode, alpha, beta)


async def test_get_number_trajectories(vfps):
    pos = vfps[1]
    pos.firmware = "04.01.21"

    assert (await pos.get_number_trajectories()) == 1


@pytest.mark.parametrize("fw", [None, "04.01.20"])
async def test_get_number_trajectories_bad_firmware(vfps, fw):
    pos = vfps[1]
    pos.firmware = fw

    assert (await pos.get_number_trajectories()) is None


PS = PositionerStatus


@pytest.fixture(autouse=True)
async def stop_pollers(vfps, vpositioners):
    """Stops the pollers so that they do not interfere with the tests."""

    await vfps.pollers.stop()


def override_reply(monkeypatch, vpositioner, command_id, response_code=None):
    """Makes a virtual positioner reply with an error code (or not reply)."""

    original = vpositioner.process_message

    async def process_message(msg, positioner_id, cid, uid):
        if cid == command_id:
            if response_code is not None:
                vpositioner.reply(cid, uid, response_code=response_code)
            return
        await original(msg, positioner_id, cid, uid)

    monkeypatch.setattr(vpositioner, "process_message", process_message)


def test_positioner_defaults():
    positioner = Positioner(1)

    assert positioner.fps is None
    assert positioner.position == (None, None)
    assert positioner.status == PS.UNKNOWN
    assert positioner.collision is False
    assert positioner.initialised is False
    assert positioner.is_bootloader() is None


def test_collision():
    positioner = Positioner(1)

    positioner.status = PS(0)
    assert positioner.collision is False

    positioner.status = PS.SYSTEM_INITIALIZED | PS.COLLISION_ALPHA
    assert positioner.collision is True


def test_initialised():
    positioner = Positioner(1)
    positioner.firmware = "10.11.12"

    positioner.status = PS.SYSTEM_INITIALIZED | PS.DATUM_ALPHA_INITIALIZED
    assert positioner.initialised is False

    positioner.status |= PS.DATUM_BETA_INITIALIZED
    assert positioner.initialised is True

    positioner.offline = True
    assert positioner.initialised is True
    assert positioner.is_bootloader() is False


def test_initialised_bootloader():
    positioner = Positioner(1)
    positioner.firmware = "10.80.12"
    positioner.flags = BootloaderStatus

    positioner.status = BootloaderStatus.UNKNOWN
    assert positioner.initialised is False

    positioner.status = BootloaderStatus.BOOTLOADER_INIT
    assert positioner.initialised is True


@pytest.mark.parametrize(
    "firmware,flags",
    [
        ("04.00.05", maskbits.PositionerStatusV4_0),
        ("04.01.00", maskbits.PositionerStatus),
        ("10.11.12", maskbits.PositionerStatus),
        ("10.80.12", maskbits.BootloaderStatus),
    ],
)
def test_get_positioner_flags(firmware, flags):
    positioner = Positioner(1)
    positioner.firmware = firmware

    assert positioner.get_positioner_flags() is flags


def test_get_positioner_flags_no_firmware():
    with pytest.raises(AssertionError):
        Positioner(1).get_positioner_flags()


async def test_reset(vfps):
    positioner = vfps[1]
    positioner.reset()

    assert positioner.position == (None, None)
    assert positioner.firmware is None
    assert positioner.status == PS.UNKNOWN


async def test_repr(vfps):
    assert "id=1" in repr(vfps[1])


async def test_get_bus_no_can(vfps):
    can = vfps.can
    vfps.can = "virtual"

    try:
        with pytest.raises(PositionerError, match="CAN bus not found"):
            vfps[1].get_bus()
    finally:
        vfps.can = can


async def test_get_bus_multibus(vfps, monkeypatch):
    interfaces = [MagicMock(), MagicMock()]
    can = vfps.can
    monkeypatch.setattr(can, "multibus", True)
    monkeypatch.setattr(can, "interfaces", interfaces)
    monkeypatch.setitem(vfps.positioner_to_bus, 1, (interfaces[1], 3))

    assert vfps[1].get_bus() == (1, 3)


async def test_send_command_no_fps():
    with pytest.raises(PositionerError, match="FPS is not set"):
        await Positioner(1).send_command(CommandID.GET_ID)


async def test_send_command_error(vfps, vpositioners, monkeypatch):
    override_reply(
        monkeypatch, vpositioners[1], CommandID.GET_ID, ResponseCode.INVALID_COMMAND
    )

    # Without error, the failed command is returned.
    with pytest.warns(JaegerUserWarning):
        command = await vfps[1].send_command(CommandID.GET_ID)
    assert command.status.failed

    with (
        pytest.warns(JaegerUserWarning),
        pytest.raises(PositionerError, match="the error message"),
    ):
        await vfps[1].send_command(CommandID.GET_ID, error="the error message")


async def test_update_position_fails(vfps, vpositioners, monkeypatch):
    override_reply(
        monkeypatch,
        vpositioners[1],
        CommandID.GET_ACTUAL_POSITION,
        ResponseCode.INVALID_COMMAND,
    )

    with (
        pytest.warns(JaegerUserWarning),
        pytest.raises(PositionerError, match="failed updating position"),
    ):
        await vfps[1].update_position()

    assert vfps[1].position == (None, None)


async def test_update_position_timed_out(vfps, vpositioners, monkeypatch):
    # The positioner does not reply, so the command times out.
    override_reply(monkeypatch, vpositioners[1], CommandID.GET_ACTUAL_POSITION)

    vfps[1].alpha, vfps[1].beta = (10.0, 20.0)

    with pytest.raises(PositionerError, match="timed out updating position"):
        await vfps[1].update_position(timeout=0.1)

    assert vfps[1].position == (None, None)


async def test_update_position_cannot_parse(vfps, mocker):
    mocker.patch.object(GetActualPosition, "get_positions", side_effect=ValueError)

    with pytest.raises(PositionerError, match="cannot parse current position"):
        await vfps[1].update_position()


async def test_update_position_value(vfps):
    await vfps[1].update_position((10.0, 20.0))
    assert vfps[1].position == (10.0, 20.0)


async def test_update_status_no_firmware(vfps, vpositioners):
    positioner = vfps[1]
    positioner.firmware = None
    vpositioners[1].status |= PS.COLLISION_ALPHA

    assert await positioner.update_status() is True

    assert positioner.firmware == "10.11.12"
    assert positioner.flags is PositionerStatus
    assert PS.COLLISION_ALPHA in positioner.status


async def test_update_status_timeout(vfps, vpositioners, monkeypatch):
    override_reply(monkeypatch, vpositioners[1], CommandID.GET_STATUS)

    with pytest.raises(PositionerError, match="cannot get status"):
        await vfps[1].update_status(timeout=0.05)


async def test_update_status_no_replies(vfps, mocker):
    command = MagicMock()
    command.replies = []
    mocker.patch.object(vfps[1], "send_command", return_value=command)

    with pytest.raises(PositionerError, match="GET_STATUS received 0 replies"):
        await vfps[1].update_status()

    assert vfps[1].status == PS.UNKNOWN


async def test_update_status_bootloader(vfps, vpositioners):
    vpositioners[1].set_bootloader()

    await vfps[1].update_firmware_version()
    await vfps[1].update_status()

    assert vfps[1].flags is BootloaderStatus
    assert vfps[1].status == BootloaderStatus.BOOTLOADER_INIT


async def test_wait_for_status(vfps):
    assert await vfps[1].wait_for_status(PS.DISPLACEMENT_COMPLETED, timeout=1)
    assert await vfps[1].wait_for_status(
        [PS.DISPLACEMENT_COMPLETED, PS.CLOSED_LOOP_ALPHA],
        timeout=1,
    )


async def test_wait_for_status_timeout(vfps):
    result = await vfps[1].wait_for_status(
        [PS.DISPLACEMENT_COMPLETED, PS.COLLISION_ALPHA],
        delay=0.01,
        timeout=0.05,
    )

    assert result is False


async def test_wait_for_status_reached_later(vfps, vpositioners):
    vpositioners[1].status &= ~PS.DISPLACEMENT_COMPLETED

    calls = {"n": 0}
    update_status = vfps[1].update_status

    async def _update_status(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 3:
            vpositioners[1].status |= PS.DISPLACEMENT_COMPLETED
        return await update_status(*args, **kwargs)

    vfps[1].update_status = _update_status

    assert await vfps[1].wait_for_status(PS.DISPLACEMENT_COMPLETED, delay=0.01)
    assert calls["n"] == 3


async def test_wait_for_status_bootloader(vfps):
    vfps[1].firmware = "10.80.12"

    with pytest.raises(JaegerError, match="cannot be scheduled in bootloader"):
        await vfps[1].wait_for_status(PS.DISPLACEMENT_COMPLETED)


async def test_initialise_offline(vfps, mocker):
    positioner = vfps[1]
    positioner.offline = True
    update_firmware = mocker.patch.object(positioner, "update_firmware_version")

    assert await positioner.initialise() is True
    update_firmware.assert_not_called()


async def test_initialise_not_initialised(vfps, vpositioners):
    vpositioners[1].status &= ~PS.DATUM_ALPHA_INITIALIZED

    with pytest.raises(PositionerError, match="failed initialising"):
        await vfps[1].initialise()


async def test_initialise_bootloader(vfps, vpositioners, mocker):
    vpositioners[1].set_bootloader()
    update_position = mocker.patch.object(vfps[1], "update_position")

    assert await vfps[1].initialise() is True

    assert vfps[1].is_bootloader()
    update_position.assert_not_called()


async def test_initialise_disabled(vfps, mocker):
    positioner = vfps[1]
    positioner.disabled = True
    set_speed = mocker.patch.object(positioner, "set_speed")

    assert await positioner.initialise(disable_precise_moves=True) is True

    set_speed.assert_not_called()
    assert positioner.precise_moves is False


async def test_initialise_old_firmware(vfps, vpositioners, mocker):
    vpositioners[1].firmware = "04.01.16"
    set_precise_move = mocker.patch.object(vfps[1], "set_precise_move")

    assert await vfps[1].initialise() is True

    assert vfps[1].firmware == "04.01.16"
    set_precise_move.assert_not_called()


async def test_initialise_precise_moves(vfps):
    assert await vfps[1].initialise(disable_precise_moves=True) is True
    assert vfps[1].precise_moves is False

    motor_speed = config["positioner"]["motor_speed"]
    assert vfps[1].speed == (motor_speed, motor_speed)


async def test_set_position(vfps):
    command = await vfps[1].set_position(10, 20)

    assert command.command_id == CommandID.SET_ACTUAL_POSITION
    assert command.status.is_done and not command.status.failed


async def test_set_speed(vfps):
    await vfps[1].set_speed(1000, 2000)
    assert vfps[1].speed == (1000, 2000)

    with pytest.raises(PositionerError, match="speed out of limits"):
        await vfps[1].set_speed(-1, 1000)

    with pytest.raises(PositionerError, match="speed out of limits"):
        await vfps[1].set_speed(1000, 6000)

    await vfps[1].set_speed(1000, 6000, force=True)
    assert vfps[1].speed == (1000, 6000)


async def test_set_precise_move_fails(vfps, vpositioners, monkeypatch):
    override_reply(
        monkeypatch,
        vpositioners[1],
        CommandID.SWITCH_OFF_PRECISE_MOVE_BETA,
        ResponseCode.INVALID_COMMAND,
    )

    with (
        pytest.warns(JaegerUserWarning),
        pytest.raises(PositionerError, match="failed switching precise moves"),
    ):
        await vfps[1].set_precise_move(False)

    # Precise moves for alpha can still be switched off.
    assert await vfps[1].set_precise_move(False, beta=False)
    assert vfps[1].precise_moves is False


CAN_MOVE_STATUS = (
    PS.SYSTEM_INITIALIZED
    | PS.DISPLACEMENT_COMPLETED
    | PS.DATUM_ALPHA_INITIALIZED
    | PS.DATUM_BETA_INITIALIZED
    | PS.CLOSED_LOOP_ALPHA
    | PS.CLOSED_LOOP_BETA
)


@pytest.mark.parametrize(
    "status,can_move",
    [
        (CAN_MOVE_STATUS, True),
        (CAN_MOVE_STATUS & ~PS.DISPLACEMENT_COMPLETED, False),
        (CAN_MOVE_STATUS | PS.COLLISION_BETA, False),
        (CAN_MOVE_STATUS & ~PS.DATUM_BETA_INITIALIZED, False),
        (CAN_MOVE_STATUS | PS.COLLISION_DETECT_ALPHA_DISABLE, False),
        (CAN_MOVE_STATUS | PS.COLLISION_DETECT_BETA_DISABLE, False),
        (CAN_MOVE_STATUS & ~PS.CLOSED_LOOP_ALPHA, False),
        (CAN_MOVE_STATUS & ~PS.CLOSED_LOOP_BETA, False),
    ],
    ids=[
        "ok",
        "moving",
        "collided",
        "not_initialised",
        "alpha_collision_disabled",
        "beta_collision_disabled",
        "alpha_open_loop",
        "beta_open_loop",
    ],
)
def test_can_move(status, can_move):
    positioner = Positioner(1)
    positioner.firmware = "10.11.12"
    positioner.status = status

    assert positioner._can_move() is can_move


def test_can_move_v4_0():
    PS40 = maskbits.PositionerStatusV4_0

    positioner = Positioner(1)
    positioner.firmware = "04.00.00"
    positioner.flags = PS40
    positioner.status = (
        PS40.SYSTEM_INITIALIZATION
        | PS40.DISPLACEMENT_COMPLETED
        | PS40.DATUM_ALPHA_INITIALIZED
        | PS40.DATUM_BETA_INITIALIZED
    )

    assert positioner._can_move() is True


@pytest.mark.parametrize("relative", [False, True])
async def test_goto_position(vfps, relative):
    command = await vfps[1]._goto_position(10.0, 20.0, relative=relative)

    if relative:
        assert command.command_id == CommandID.GO_TO_RELATIVE_POSITION
    else:
        assert command.command_id == CommandID.GO_TO_ABSOLUTE_POSITION

    alpha_time, beta_time = command.get_move_time()[1]
    assert 0 < alpha_time < beta_time


async def test_goto_position_fails(vfps, vpositioners, monkeypatch):
    override_reply(
        monkeypatch,
        vpositioners[1],
        CommandID.GO_TO_ABSOLUTE_POSITION,
        ResponseCode.VALUE_OUT_OF_RANGE,
    )

    with (
        pytest.warns(JaegerUserWarning),
        pytest.raises(PositionerError, match="failed going to position"),
    ):
        await vfps[1]._goto_position(500.0, 20.0)


@pytest.mark.parametrize(
    "alpha,beta,command_id",
    [
        (True, True, CommandID.GO_TO_DATUMS),
        (True, False, CommandID.GO_TO_DATUM_ALPHA),
        (False, True, CommandID.GO_TO_DATUM_BETA),
    ],
)
async def test_home(vfps, mocker, alpha, beta, command_id):
    send_command = mocker.spy(vfps[1], "send_command")

    await vfps[1].home(alpha=alpha, beta=beta)

    assert send_command.call_args_list[0].args[0] == command_id.name
