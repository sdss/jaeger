#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_commands.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
import builtins
import logging
import pathlib
from unittest.mock import AsyncMock, MagicMock

import pytest

from jaeger import can_log, config
from jaeger.commands import CommandID
from jaeger.commands.base import UID_POOL, Command, EmptyPool, Reply, SuperMessage
from jaeger.commands.bootloader import GetFirmwareVersion, load_firmware
from jaeger.commands.goto import (
    GotoAbsolutePosition,
    GotoRelativePosition,
    SetActualPosition,
    SetCurrent,
    SetSpeed,
)
from jaeger.commands.status import (
    GetActualPosition,
    GetCurrent,
    GetID,
    GetNumberTrajectories,
    GetStatus,
    GetTemperature,
    SetNumberTrajectories,
    SwitchLEDOff,
)
from jaeger.exceptions import CommandError, JaegerError, JaegerUserWarning
from jaeger.interfaces import Message
from jaeger.maskbits import CommandStatus, ResponseCode
from jaeger.utils import (
    bytes_to_int,
    get_identifier,
    int_to_bytes,
    motor_steps_to_angle,
)


MOTOR_STEPS = config["positioner"]["motor_steps"]
TIME_STEP = config["positioner"]["time_step"]

FIRMWARE_FILE = pathlib.Path(__file__).parent / "data/firmware.bin"


def make_reply(
    command: Command,
    positioner_id: int,
    uid: int | None = None,
    response_code: ResponseCode = ResponseCode.COMMAND_ACCEPTED,
    data: bytes | bytearray = b"",
    command_id: CommandID | None = None,
) -> Message:
    """Creates a reply message for a command."""

    if uid is None:
        uid = 0 if command.is_broadcast else command.message_uids[0]

    arbitration_id = get_identifier(
        positioner_id,
        int(command_id or command.command_id),
        uid=uid,
        response_code=response_code,
    )

    return Message(arbitration_id=arbitration_id, data=bytearray(data))


def start[T: Command](command: T) -> T:
    """Generates the messages for a command and marks it as running."""

    command.get_messages()
    command.status = CommandStatus.RUNNING

    return command


# Base command


async def test_super_message_standard_id():
    command = GetStatus(1)
    message = SuperMessage(command, positioner_id=5, extended_id=False)

    assert message.arbitration_id == 5
    assert message.is_extended_id is False
    assert message.data == bytearray([])


async def test_reply():
    command = start(GetStatus(1))
    reply = Reply(make_reply(command, 1), command=command)

    assert reply.positioner_id == 1
    assert reply.command_id == CommandID.GET_STATUS
    assert reply.response_code == ResponseCode.COMMAND_ACCEPTED
    assert "GET_STATUS" in repr(reply)

    # A reply without a command.
    assert "NONE" in repr(Reply(make_reply(command, 1)))

    # Reply for a different command.
    with pytest.raises(AssertionError, match="do not match"):
        Reply(make_reply(command, 1, command_id=CommandID.GET_ID), command=command)

    command.cancel()


@pytest.mark.parametrize(
    "positioner_ids,error",
    [
        ([1, 1], "must be unique"),
        ([0, 1], "Broadcasts cannot be mixed"),
    ],
)
async def test_command_bad_positioner_ids(positioner_ids, error):
    with pytest.raises(JaegerError, match=error):
        GetStatus(positioner_ids)


async def test_command_broadcast_not_broadcastable():
    with pytest.raises(JaegerError, match="cannot be broadcast"):
        GetActualPosition(0)


async def test_command_data_formats():
    # Single bytearray for all positioners.
    command = GetStatus([1, 2], data=bytearray(b"\x01"))
    assert command.data == {1: [bytearray(b"\x01")], 2: [bytearray(b"\x01")]}

    # List of messages for all positioners.
    command = GetStatus([1, 2], data=[bytearray(b"\x01"), bytearray(b"\x02")])
    assert command.data[2] == [bytearray(b"\x01"), bytearray(b"\x02")]
    assert command._n_replies == 4

    # Dictionary of data.
    command = GetStatus(
        [1, 2, 3],
        data={1: None, 2: [bytearray(b"\x01")], 3: bytearray(b"\x02")},
    )
    assert command.data == {
        1: [bytearray()],
        2: [bytearray(b"\x01")],
        3: [bytearray(b"\x02")],
    }

    with pytest.raises(ValueError, match="Invalid data"):
        GetStatus(1, data={1: 5})  # type: ignore

    with pytest.raises(ValueError, match="Invalid data"):
        GetStatus(1, data="data")  # type: ignore


CMD_ERROR_XFAIL = pytest.mark.xfail(
    reason="Command.__init__ raises CommandError before command_uid is set, "
    "and CommandError.__init__ inspects the caller's 'self' and reads "
    "command.command_uid, so an AttributeError is raised instead.",
    raises=AttributeError,
    strict=True,
)


@CMD_ERROR_XFAIL
async def test_command_broadcast_multiple_data_packets():
    with pytest.raises(CommandError, match="single data packet"):
        GetStatus(0, data=[bytearray(b"\x01"), bytearray(b"\x02")])


async def test_command_broadcast_data():
    command = GetStatus(0, n_positioners=3)
    assert command._n_replies == 3

    command = GetStatus(0)
    assert command._n_replies is None


@CMD_ERROR_XFAIL
async def test_command_broadcast_negative_timeout_fails():
    with pytest.raises(CommandError, match="timeout is required"):
        GetStatus(0, timeout=-1)


async def test_command_broadcast_negative_timeout():
    # Allowed if n_positioners is set.
    command = GetStatus(0, timeout=-1, n_positioners=1)
    assert command.timeout == -1


async def test_command_repr_and_name():
    command = GetStatus([1, 2])

    assert command.name == "GET_STATUS"
    assert "GET_STATUS" in repr(command)
    assert "READY" in repr(command)

    assert Command.get_replies(command) == {}


async def test_command_process_reply():
    command = start(GetStatus([1, 2], timeout=1))

    await command.process_reply(make_reply(command, 1, uid=command.message_uids[0]))
    assert not command.done()

    await command.process_reply(make_reply(command, 2, uid=command.message_uids[1]))
    assert command.done()
    assert command.status == CommandStatus.DONE
    assert len(command.replies) == 2
    assert command.end_time is not None


async def test_command_process_reply_failed():
    command = start(GetStatus(1, timeout=1))

    with pytest.warns(JaegerUserWarning, match="VALUE_OUT_OF_RANGE"):
        await command.process_reply(
            make_reply(command, 1, response_code=ResponseCode.VALUE_OUT_OF_RANGE)
        )

    assert command.status == CommandStatus.FAILED


@pytest.mark.parametrize("ignore_unknown", [True, False])
async def test_command_process_reply_unknown(ignore_unknown):
    command = start(GetStatus(1, timeout=1, ignore_unknown=ignore_unknown))
    reply = make_reply(command, 1, response_code=ResponseCode.UNKNOWN_COMMAND)

    if ignore_unknown:
        await command.process_reply(reply)
        assert command.status == CommandStatus.DONE
    else:
        with pytest.warns(JaegerUserWarning, match="UNKNOWN_COMMAND"):
            await command.process_reply(reply)
        assert command.status == CommandStatus.FAILED


async def test_command_process_reply_uid_mismatch():
    command = start(GetStatus(1, timeout=1))
    bad_uid = 1 if command.message_uids[0] != 1 else 2

    await command.process_reply(make_reply(command, 1, uid=bad_uid))

    assert command.status == CommandStatus.FAILED


async def test_command_process_reply_too_many_replies():
    command = start(GetStatus(0, timeout=1, n_positioners=1))

    # Mimic a reply that has been received but not processed.
    command.replies.append(Reply(make_reply(command, 2), command=command))

    await command.process_reply(make_reply(command, 1))

    assert command.status == CommandStatus.FAILED


async def test_command_process_reply_broadcast_no_n_positioners():
    command = start(GetStatus(0, timeout=1))

    await command.process_reply(make_reply(command, 1))
    await command.process_reply(make_reply(command, 2))

    # Without n_positioners, a broadcast only finishes when it times out.
    assert not command.done()
    assert len(command.replies) == 2

    command.cancel()


async def test_command_process_reply_non_commanded():
    command = start(GetStatus(1, timeout=1))

    await command.process_reply(make_reply(command, 2))

    assert command.replies == []
    assert command.status == CommandStatus.RUNNING

    command.cancel()


@pytest.mark.parametrize(
    "status",
    [CommandStatus.TIMEDOUT, CommandStatus.CANCELLED, CommandStatus.READY],
    ids=["TIMEDOUT", "CANCELLED", "READY"],
)
async def test_command_process_reply_not_running(status):
    command = GetStatus(1, timeout=1)
    command.get_messages()
    command._status = status

    await command.process_reply(make_reply(command, 1))

    assert command.replies == []


async def test_command_timeout():
    command = start(GetStatus(1, timeout=0.01))

    await asyncio.wait_for(command, 1)
    assert command.status == CommandStatus.TIMEDOUT


async def test_command_timeout_zero():
    command = start(GetStatus(0, timeout=0))

    assert command.done()
    assert command.status == CommandStatus.TIMEDOUT


async def test_command_timeout_negative():
    command = start(GetStatus(1, timeout=-1))

    await asyncio.sleep(0.01)
    assert command._timeout_handle is None
    assert not command.done()

    command.cancel()
    assert command.status == CommandStatus.CANCELLED


async def test_command_finish_timed_out_with_replies():
    command = start(GetStatus(1, timeout=1))
    command.finish_command(CommandStatus.TIMEDOUT, silent=True)

    assert command.status == CommandStatus.TIMEDOUT


async def test_command_status_done_finishes():
    command = start(GetStatus(1, timeout=1))
    command.status = CommandStatus.FAILED

    assert command.done()


@pytest.mark.parametrize("is_coroutine", [False, True])
async def test_command_done_callback(is_coroutine):
    if is_coroutine:
        callback = AsyncMock()
    else:
        callback = MagicMock()

    command = start(GetStatus(1, timeout=1, done_callback=callback))
    await command.process_reply(make_reply(command, 1))

    await asyncio.sleep(0)

    callback.assert_called_once()


async def test_command_done_callback_not_called_on_failure():
    callback = MagicMock()

    command = start(GetStatus(1, timeout=1, done_callback=callback))
    command.cancel()

    callback.assert_not_called()


async def test_command_messages_already_sent():
    command = start(GetStatus(1, timeout=1))

    with pytest.raises(CommandError, match="already been sent"):
        command.get_messages()

    command.cancel()


async def test_command_empty_pool():
    # Use a positioner ID that is not used anywhere else.
    pid = 2000
    command = GetStatus(pid, data=[bytearray(b"\x01"), bytearray(b"\x02")])

    pool = UID_POOL[CommandID.GET_STATUS][pid]
    saved = set(pool)

    try:
        # Leave only one UID available.
        pool.clear()
        pool.add(1)

        with pytest.raises(EmptyPool):
            command.get_messages()

        # The UID taken for the first message is returned to the pool.
        assert pool == {1}

    finally:
        pool.clear()
        pool.update(saved)


async def test_command_uids_returned():
    command = start(GetStatus([1, 2], timeout=1))
    uids = command.message_uids

    assert uids[0] not in UID_POOL[CommandID.GET_STATUS][1]

    command.cancel()

    assert uids[0] in UID_POOL[CommandID.GET_STATUS][1]
    assert uids[1] in UID_POOL[CommandID.GET_STATUS][2]


# Status commands


async def test_get_id():
    command = start(GetID(0, n_positioners=2))
    await command.process_reply(make_reply(command, 4))
    await command.process_reply(make_reply(command, 7))

    assert command.get_ids() == [4, 7]


async def test_get_status():
    command = start(GetStatus(1))
    await command.process_reply(make_reply(command, 1, data=int_to_bytes(123, "u8")))

    assert command.get_replies() == {1: 123}


async def test_get_actual_position():
    data = GetActualPosition.encode(90.0, 180.0)
    alpha_steps, beta_steps = motor_steps_to_angle(90.0, 180.0, inverse=True)

    assert bytes_to_int(data[0:4], "i4") == int(alpha_steps)
    assert bytes_to_int(data[4:8], "i4") == int(beta_steps)

    command = start(GetActualPosition(1))
    await command.process_reply(make_reply(command, 1, data=data))

    assert command.get_replies()[1] == pytest.approx((90.0, 180.0), abs=1e-3)


async def test_get_current():
    command = start(GetCurrent(1))
    data = int_to_bytes(10, "i4") + int_to_bytes(-20, "i4")
    await command.process_reply(make_reply(command, 1, data=data))

    assert command.get_replies() == {1: (10, -20)}


async def test_get_temperature():
    command = start(GetTemperature([1, 2]))

    uid1, uid2 = command.message_uids
    await command.process_reply(
        make_reply(command, 1, uid=uid1, data=int_to_bytes(100))
    )
    await command.process_reply(
        make_reply(command, 2, uid=uid2, data=int_to_bytes(100))
    )

    assert command.get_temperatures() == {1: 100, 2: 100}


@pytest.mark.xfail(
    reason="GetTemperature.get_replies() calls itself instead of "
    "get_temperatures(), causing infinite recursion.",
    raises=RecursionError,
    strict=True,
)
async def test_get_temperature_get_replies():
    command = start(GetTemperature(1))
    await command.process_reply(make_reply(command, 1, data=int_to_bytes(100)))

    assert command.get_replies() == {1: 100}


@pytest.mark.xfail(
    reason="GetTemperature.get_temperatures() reads the data of the first "
    "reply (self.replies[0]) for every positioner.",
    strict=True,
)
async def test_get_temperature_multiple_positioners():
    command = start(GetTemperature([1, 2]))

    uid1, uid2 = command.message_uids
    await command.process_reply(
        make_reply(command, 1, uid=uid1, data=int_to_bytes(100))
    )
    await command.process_reply(
        make_reply(command, 2, uid=uid2, data=int_to_bytes(200))
    )

    assert command.get_temperatures() == {1: 100, 2: 200}


@pytest.mark.xfail(
    reason="SwitchLEDOff.command_id is CommandID.SWITCH_LED_ON instead of "
    "CommandID.SWITCH_LED_OFF.",
    strict=True,
)
def test_switch_led_off_command_id():
    assert SwitchLEDOff.command_id == CommandID.SWITCH_LED_OFF


async def test_get_number_trajectories():
    command = start(GetNumberTrajectories([1, 2]))

    uid1, uid2 = command.message_uids
    await command.process_reply(make_reply(command, 1, uid=uid1, data=b""))
    await command.process_reply(make_reply(command, 2, uid=uid2, data=int_to_bytes(42)))

    assert command.get_replies() == {1: None, 2: 42}


async def test_set_number_trajectories():
    command = SetNumberTrajectories(1, 10)
    assert bytes_to_int(command.data[1][0]) == 10

    command = SetNumberTrajectories([1, 2], {1: 5, 2: 6})
    assert bytes_to_int(command.data[2][0]) == 6

    with pytest.raises(TypeError):
        SetNumberTrajectories(1, "10")  # type: ignore


# Goto commands


async def test_goto_absolute_position():
    command = GotoAbsolutePosition(1, alpha=90.0, beta=45.0)
    data = command.data[1][0]

    assert GotoAbsolutePosition.decode(data) == pytest.approx((90.0, 45.0), abs=1e-3)

    # Without positions, no data is set.
    assert GotoAbsolutePosition(1).data == {1: [bytearray()]}

    command = start(GotoAbsolutePosition(1, alpha=90.0, beta=45.0))
    reply_data = int_to_bytes(100, "i4") + int_to_bytes(200, "i4")
    await command.process_reply(make_reply(command, 1, data=reply_data))

    assert command.get_replies() == {
        1: (pytest.approx(100 * TIME_STEP), pytest.approx(200 * TIME_STEP))
    }


async def test_goto_relative_position():
    command = GotoRelativePosition(1, alpha=-10.0, beta=5.0)

    assert command.command_id == CommandID.GO_TO_RELATIVE_POSITION
    assert command.move_command is True
    assert GotoRelativePosition.decode(command.data[1][0]) == pytest.approx(
        (-10.0, 5.0), abs=1e-3
    )


async def test_set_actual_position():
    command = SetActualPosition(1, alpha=90.0, beta=180.0)
    data = command.data[1][0]

    assert bytes_to_int(data[0:4], "i4") == int(MOTOR_STEPS / 4)
    assert bytes_to_int(data[4:8], "i4") == int(MOTOR_STEPS / 2)

    assert SetActualPosition(1).data == {1: [bytearray()]}


@pytest.mark.parametrize("CommandClass", [SetSpeed, SetCurrent])
async def test_set_speed_current(CommandClass):
    command = CommandClass(1, alpha=1000, beta=2000.5)
    data = command.data[1][0]

    assert bytes_to_int(data[0:4]) == 1000
    assert bytes_to_int(data[4:8]) == 2000

    assert CommandClass(1).data == {1: [bytearray()]}

    with pytest.raises(AssertionError):
        CommandClass(1, alpha=-1, beta=1000)


def test_set_speed_encode():
    data = SetSpeed.encode(1000, 2000)
    assert bytes_to_int(data[0:4]) == 1000
    assert bytes_to_int(data[4:8]) == 2000


# Bootloader


def test_firmware_encode():
    data = GetFirmwareVersion.encode("04.01.21")
    assert list(data) == [21, 1, 4]


async def test_get_firmware():
    command = start(GetFirmwareVersion(1))
    data = GetFirmwareVersion.encode("10.80.05")
    await command.process_reply(make_reply(command, 1, data=data))

    assert command.get_replies() == {1: "10.80.05"}


@pytest.fixture()
async def boot_fps(vfps, vpositioners):
    """A virtual FPS in which all the positioners are in bootloader mode."""

    for vpositioner in vpositioners.values():
        vpositioner.set_bootloader()

    await vfps.initialise()

    yield vfps


async def test_load_firmware_no_bootloader(vfps, vpositioners):
    with pytest.raises(JaegerError, match="no positioners found in bootloader"):
        await load_firmware(vfps, FIRMWARE_FILE)


async def test_load_firmware_some_not_bootloader(boot_fps, vpositioners):
    vpositioners[2].set_bootloader(False)
    await boot_fps.update_firmware_version()
    await boot_fps.update_status()

    with pytest.raises(JaegerError, match="1 positioners not in bootloader mode"):
        await load_firmware(boot_fps, FIRMWARE_FILE)


async def test_load_firmware(boot_fps, vpositioners, mocker):
    callback = MagicMock()

    # Replace the CAN file logger with a dummy one to test it is removed while
    # loading the firmware and restored after.
    fh = logging.NullHandler()
    mocker.patch.object(can_log, "fh", fh)
    can_log.handlers.append(fh)

    try:
        result = await load_firmware(
            boot_fps,
            FIRMWARE_FILE,
            positioners=[1, 2],
            messages_per_positioner=4,
            show_progressbar=True,
            progress_callback=callback,
        )

        assert fh in can_log.handlers
    finally:
        can_log.handlers.remove(fh)

    assert result is True

    expected = FIRMWARE_FILE.read_bytes().strip()[-8:].decode()
    assert vpositioners[1].firmware == expected
    assert vpositioners[2].firmware == expected
    assert vpositioners[3].firmware != expected

    n_chunks = callback.call_args.args[1]
    assert n_chunks == -(-FIRMWARE_FILE.stat().st_size // 8)
    assert callback.call_args.args[0] >= n_chunks


async def test_load_firmware_no_progressbar(boot_fps, monkeypatch):
    real_import = builtins.__import__

    def _import(name, *args, **kwargs):
        if name == "progressbar":
            raise ImportError()
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _import)

    with pytest.warns(JaegerUserWarning, match="progressbar2 is not installed"):
        assert await load_firmware(
            boot_fps,
            FIRMWARE_FILE,
            positioners=[1],
            show_progressbar=True,
        )


async def test_load_firmware_start_fails(boot_fps, vpositioners):
    # Positioner 1 rejects START_FIRMWARE_UPGRADE if it's not in bootloader mode.
    vpositioners[1].firmware = "10.11.12"

    with pytest.warns(JaegerUserWarning, match="INVALID_COMMAND"):
        assert await load_firmware(boot_fps, FIRMWARE_FILE, positioners=[1]) is False


async def test_load_firmware_data_fails(boot_fps, vpositioners, mocker):
    fh = logging.NullHandler()
    mocker.patch.object(can_log, "fh", fh)
    can_log.handlers.append(fh)

    # Corrupt the CRC so that the last chunk fails.
    original = vpositioners[1].process_message

    async def process_message(msg, positioner_id, command_id, uid):
        await original(msg, positioner_id, command_id, uid)
        if command_id == CommandID.START_FIRMWARE_UPGRADE:
            vpositioners[1]._crc32 += 1

    mocker.patch.object(vpositioners[1], "process_message", process_message)

    try:
        with pytest.warns(JaegerUserWarning, match="VALUE_OUT_OF_RANGE"):
            result = await load_firmware(boot_fps, FIRMWARE_FILE, positioners=[1])

        # The file handler is restored.
        assert fh in can_log.handlers
    finally:
        can_log.handlers.remove(fh)

    assert result is False
