#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_can.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
import importlib
import logging
import time
from unittest.mock import AsyncMock, MagicMock

from typing import Any, cast

import pytest

from jaeger import config
from jaeger.can import INTERFACES, CANnetInterface, JaegerCAN
from jaeger.commands import CommandID
from jaeger.commands.base import EmptyPool
from jaeger.commands.status import GetActualPosition, GetStatus
from jaeger.exceptions import JaegerCANError, JaegerError
from jaeger.interfaces import Message, VirtualBus
from jaeger.interfaces import virtual as virtual_module
from jaeger.interfaces.cannet import CANNetMessage
from jaeger.maskbits import CommandStatus, ResponseCode
from jaeger.utils import get_identifier


# jaeger.can is shadowed by the actor command group with the same name.
can_module = importlib.import_module("jaeger.can")

# A virtual channel that is not used by the virtual FPS.
CHANNEL = "jaeger_test_can"


class FakeBus:
    """A bus that records the messages sent to it."""

    def __init__(self, channel, buses=None, open_result=True, open_error=None, **kw):
        self.channel = channel
        self.buses = buses or [1]
        self.kwargs = kw
        self.sent = []
        self.written = []
        self.closed = False
        self._open_result = open_result
        self._open_error = open_error

    async def open(self):
        if self._open_error:
            raise self._open_error
        return self._open_result

    def close(self):
        self.closed = True

    def send(self, msg, bus=None):
        self.sent.append((msg, bus))

    def write(self, string):
        self.written.append(string)

    async def get(self):
        await asyncio.Event().wait()


@pytest.fixture()
def fake_interface(monkeypatch):
    """Registers ``fake`` and ``fake_multibus`` interfaces."""

    monkeypatch.setitem(INTERFACES, "fake", {"class_": FakeBus, "multibus": False})
    monkeypatch.setitem(
        INTERFACES,
        "fake_multibus",
        {"class_": FakeBus, "multibus": True},
    )


@pytest.fixture()
async def jcan(fake_interface):
    """A started JaegerCAN with two fake interfaces."""

    instance = await JaegerCAN("fake", ["chan1", "chan2"]).start()

    yield instance

    instance.stop()


@pytest.fixture()
def virtual_profile(monkeypatch):
    """Adds a virtual CAN profile with a channel not used by other tests."""

    monkeypatch.setitem(
        config["profiles"],
        "test_virtual",
        {"interface": "virtual", "channel": CHANNEL},
    )

    yield "test_virtual"

    virtual_module.queues.pop(CHANNEL, None)


def make_message(positioner_id, command_id, uid=0, data=b""):
    return Message(
        arbitration_id=get_identifier(positioner_id, int(command_id), uid=uid),
        data=bytearray(data),
    )


def test_invalid_interface():
    with pytest.raises(ValueError, match="Invalid interface"):
        JaegerCAN("bad_interface", [])


async def test_start_interface_not_supported(monkeypatch):
    monkeypatch.setitem(INTERFACES, "fake", {"class_": None, "multibus": False})

    with pytest.raises(ValueError, match="Interface fake is not supported"):
        await JaegerCAN("fake", ["chan"]).start()


async def test_start_single_channel(fake_interface):
    jcan = await JaegerCAN(
        "fake",
        "chan1",  # ty: ignore[invalid-argument-type]
        interface_args={"buses": [2]},
    ).start()

    assert jcan._started
    assert jcan.channels == ["chan1"]
    assert len(jcan.interfaces) == 1
    assert jcan.interfaces[0].buses == [2]

    jcan.stop()

    assert jcan._started is False
    assert jcan.interfaces == []
    assert jcan.notifier is None


@pytest.mark.parametrize(
    "interface_args",
    [
        {"open_result": False},
        {"open_error": ConnectionResetError()},
        {"open_error": ConnectionRefusedError()},
        {"open_error": OSError()},
    ],
)
async def test_start_connection_fails(fake_interface, interface_args, mocker):
    log_error = mocker.patch.object(can_module.log, "error")

    jcan = await JaegerCAN("fake", ["chan1"], interface_args=interface_args).start()

    # The interface is not added but the CAN is started.
    assert jcan.interfaces == []
    assert jcan._started
    log_error.assert_called_once()
    assert "connection to fake:chan1 failed" in log_error.call_args.args[0]

    jcan.stop()


async def test_start_unexpected_error(fake_interface):
    jcan = JaegerCAN("fake", ["chan1"], interface_args={"open_error": KeyError("x")})

    with pytest.raises(KeyError, match="connection to fake:chan1 failed"):
        await jcan.start()


async def test_create_profile(virtual_profile):
    jcan = await JaegerCAN.create(virtual_profile)

    try:
        assert type(jcan) is JaegerCAN
        assert jcan.interface_type == "virtual"
        assert jcan.channels == [CHANNEL]
        assert isinstance(jcan.interfaces[0], VirtualBus)
    finally:
        jcan.stop()


async def test_create_default_profile(virtual_profile, monkeypatch):
    monkeypatch.setitem(config["profiles"], "default", virtual_profile)

    jcan = await JaegerCAN.create()
    jcan.stop()

    assert jcan.channels == [CHANNEL]


async def test_create_channels(fake_interface, monkeypatch):
    monkeypatch.setitem(
        config["profiles"],
        "test_fake",
        {"interface": "fake", "channels": ["a", "b"], "buses": [3]},
    )

    jcan = await JaegerCAN.create("test_fake")
    jcan.stop()

    assert jcan.channels == ["a", "b"]
    assert jcan.interface_args == {"buses": [3]}


async def test_create_interface_type(fake_interface):
    jcan = await JaegerCAN.create(interface_type="fake", channels=["a"])
    jcan.stop()

    assert jcan.channels == ["a"]


async def test_create_cannet(fake_interface, monkeypatch):
    monkeypatch.setitem(INTERFACES, "cannet", INTERFACES["fake_multibus"])

    jcan = await JaegerCAN.create(interface_type="cannet", channels=["a"])

    try:
        assert isinstance(jcan, CANnetInterface)
        assert jcan.multibus is True

        interface = cast(Any, jcan.interfaces[0])
        assert interface.written[:2] == ["DEV IDENTIFY", "DEV VERSION"]

        assert jcan.device_status_poller is not None
        assert jcan.device_status_poller.running
    finally:
        jcan.stop()

    # Stopping the CAN schedules stopping the device poller.
    await asyncio.sleep(0.01)
    assert not jcan.device_status_poller.running


@pytest.mark.parametrize(
    "profiles,error,match",
    [
        ({"default": "virtual"}, ValueError, "Invalid interface profile bad"),
        (
            {"bad": {"interface": "bad_interface", "channel": "a"}},
            ValueError,
            "invalid interface bad_interface",
        ),
        ({"bad": {"interface": "virtual"}}, KeyError, "channel or channels"),
    ],
)
async def test_create_profile_errors(monkeypatch, profiles, error, match):
    monkeypatch.setitem(config, "profiles", profiles)

    with pytest.raises(error, match=match):
        await JaegerCAN.create("bad")


async def test_create_no_profiles(monkeypatch):
    monkeypatch.delitem(config, "profiles")

    with pytest.raises(ValueError, match="No 'interfaces' section"):
        await JaegerCAN.create()


async def test_create_no_default_profile(monkeypatch):
    monkeypatch.setitem(config, "profiles", {"virtual": {}})

    with pytest.raises(ValueError, match="Default interface not defined"):
        await JaegerCAN.create()


async def test_create_profile_and_interface_type(virtual_profile, fake_interface):
    with pytest.raises(JaegerCANError, match="mutually exclusive"):
        jcan = await JaegerCAN.create(virtual_profile, interface_type="fake")
        jcan.stop()


def test_print_profiles():
    assert JaegerCAN.print_profiles() == list(config["profiles"])


async def test_send_messages(jcan):
    command = GetStatus([1, 2], timeout=1)
    jcan.send_messages(command)

    assert command.status == CommandStatus.RUNNING
    assert len(jcan.running_commands) == 2

    # Not multibus, so all the messages are sent to all the interfaces.
    for interface in jcan.interfaces:
        assert len(interface.sent) == 2
        assert all(bus is None for _, bus in interface.sent)

    command.cancel()


async def test_send_messages_multibus(jcan):
    fps = MagicMock()
    fps.positioner_to_bus = {1: (jcan.interfaces[1], 3)}
    jcan.fps = fps

    command = GetStatus([1, 2], timeout=1)
    jcan.send_messages(command)

    # Positioner 1 is only sent to the second interface and bus 3. Positioner 2
    # is not in the map so it's sent to all the interfaces.
    sent0 = [(msg.positioner_id, bus) for msg, bus in jcan.interfaces[0].sent]
    sent1 = [(msg.positioner_id, bus) for msg, bus in jcan.interfaces[1].sent]

    assert sent0 == [(2, None)]
    assert sent1 == [(1, 3), (2, None)]

    command.cancel()


async def test_send_messages_not_ready(jcan):
    command = GetStatus(1, timeout=1)
    command._status = CommandStatus.DONE

    jcan.send_messages(command)

    assert command.status == CommandStatus.CANCELLED
    assert jcan.interfaces[0].sent == []

    # Cancelled commands are ignored silently.
    command = GetStatus(1, timeout=1)
    command.cancel()

    jcan.send_messages(command)
    assert jcan.interfaces[0].sent == []


async def test_send_messages_failed(jcan):
    command = GetStatus(1, timeout=1, data=[bytearray(b"1"), bytearray(b"2")])

    get_messages = command.get_messages

    def _get_messages():
        messages = get_messages()
        command._status = CommandStatus.FAILED
        return messages

    command.get_messages = _get_messages  # ty: ignore[invalid-assignment]

    jcan.send_messages(command)

    # No messages are sent since the command has failed.
    assert jcan.interfaces[0].sent == []


async def test_process_command_queue(jcan):
    command = GetStatus(1, timeout=1)
    jcan.command_queue.put_nowait(command)

    await asyncio.sleep(0.01)

    assert command.status == CommandStatus.RUNNING
    assert len(jcan.interfaces[0].sent) == 1

    command.cancel()


async def test_process_command_queue_not_ready(jcan):
    cancelled = GetStatus(1, timeout=1)
    cancelled.cancel()

    done = GetStatus(1, timeout=1)
    done._status = CommandStatus.DONE

    jcan.command_queue.put_nowait(cancelled)
    jcan.command_queue.put_nowait(done)

    await asyncio.sleep(0.01)

    assert cancelled.status == CommandStatus.CANCELLED
    assert done.status == CommandStatus.CANCELLED
    assert jcan.interfaces[0].sent == []


class _FakeLoopAsyncio:
    """Proxy for the asyncio module whose event loop records ``call_later``."""

    def __init__(self):
        self.loop = MagicMock()

    def __getattr__(self, name):
        return getattr(asyncio, name)

    def get_event_loop(self):
        return self.loop


async def test_process_command_queue_empty_pool_broadcast(jcan, monkeypatch):
    fake_asyncio = _FakeLoopAsyncio()
    monkeypatch.setattr(can_module, "asyncio", fake_asyncio)
    call_later = fake_asyncio.loop.call_later

    monkeypatch.setattr(
        jcan,
        "send_messages",
        MagicMock(side_effect=EmptyPool("no UIDs", command=False)),
    )

    command = GetStatus(0, timeout=1)
    jcan.command_queue.put_nowait(command)
    await asyncio.sleep(0.01)

    # The broadcast is requeued after one second.
    call_later.assert_called_once_with(1, jcan.command_queue.put_nowait, command)


async def test_process_command_queue_empty_pool(jcan, monkeypatch):
    monkeypatch.setattr(
        jcan,
        "send_messages",
        MagicMock(side_effect=EmptyPool("no UIDs", command=False)),
    )

    command = GetStatus(1, timeout=0.1)
    jcan.command_queue.put_nowait(command)

    await asyncio.wait_for(command, 0.5)
    assert command.status == CommandStatus.FAILED


async def test_process_command_queue_jaeger_error(jcan, monkeypatch, mocker):
    monkeypatch.setattr(
        jcan,
        "send_messages",
        MagicMock(side_effect=[JaegerError("some error"), None]),
    )
    log_error = mocker.patch.object(can_module.can_log, "error")

    failed_command = GetStatus(1, timeout=1)
    jcan.command_queue.put_nowait(failed_command)
    jcan.command_queue.put_nowait(GetStatus(1, timeout=1))
    await asyncio.sleep(0.01)

    log_error.assert_called_once()
    assert "some error" in log_error.call_args.args[0]

    # The command that failed is finished instead of left hanging.
    await asyncio.wait_for(failed_command, 0.5)
    assert failed_command.status == CommandStatus.FAILED

    # The queue continues processing commands.
    assert jcan.send_messages.call_count == 2


async def test_process_reply(jcan, mocker):
    command = GetStatus([1, 2], timeout=1)
    jcan.send_messages(command)

    process_reply = mocker.patch.object(command, "process_reply")

    uid = command.message_uids[0]
    await jcan._process_reply_queue(make_message(1, CommandID.GET_STATUS, uid=uid))
    await asyncio.sleep(0)

    process_reply.assert_called_once()

    command.cancel()


async def test_process_reply_broadcast(jcan, mocker):
    command = GetStatus(0, timeout=1)
    jcan.send_messages(command)

    process_reply = mocker.patch.object(command, "process_reply")

    await jcan._process_reply_queue(make_message(5, CommandID.GET_STATUS))
    await jcan._process_reply_queue(make_message(6, CommandID.GET_STATUS))
    await asyncio.sleep(0)

    assert process_reply.call_count == 2

    command.cancel()


async def test_process_reply_not_matched(jcan, mocker):
    command = GetStatus(1, timeout=1)
    jcan.send_messages(command)

    process_reply = mocker.patch.object(command, "process_reply")
    uid = command.message_uids[0]

    # Different command and positioner
    await jcan._process_reply_queue(make_message(1, CommandID.GET_ID, uid=uid))
    await jcan._process_reply_queue(make_message(2, CommandID.GET_STATUS, uid=uid))

    # Matching key but the UID is not one of the command messages.
    bad_uid = 1 if uid != 1 else 2
    key = (1 << 25) + (int(CommandID.GET_STATUS) << 15) + bad_uid
    jcan.running_commands[key] = command
    await jcan._process_reply_queue(make_message(1, CommandID.GET_STATUS, uid=bad_uid))

    await asyncio.sleep(0)
    process_reply.assert_not_called()

    command.cancel()


async def test_process_reply_command_done(jcan, mocker):
    """Late replies to a completed command are ignored."""

    command = GetStatus(1, timeout=1)
    jcan.send_messages(command)

    process_reply = mocker.patch.object(command, "process_reply")
    uid = command.message_uids[0]
    command.cancel()

    # The command is not removed until a new command is sent.
    assert command in jcan.running_commands.values()

    await jcan._process_reply_queue(make_message(1, CommandID.GET_STATUS, uid=uid))
    await asyncio.sleep(0)
    process_reply.assert_not_called()

    # With a broadcast running, the reply is for the broadcast.
    broadcast = GetStatus(0, timeout=1, n_positioners=1)
    jcan.send_messages(broadcast)
    assert set(jcan.running_commands.values()) == {broadcast}

    process_reply = mocker.patch.object(broadcast, "process_reply")
    await jcan._process_reply_queue(make_message(1, CommandID.GET_STATUS))
    await asyncio.sleep(0)
    process_reply.assert_called_once()

    broadcast.cancel()


async def test_process_reply_refresh_once_per_command(jcan, mocker):
    refresh = mocker.spy(jcan, "refresh_running_commands")

    command = GetStatus([1, 2, 3], timeout=1)
    jcan.send_messages(command)

    for message in command.messages:
        await jcan._process_reply_queue(
            make_message(message.positioner_id, CommandID.GET_STATUS, uid=message.uid)
        )

    await command

    assert command.status == CommandStatus.DONE
    refresh.assert_called_once()


async def test_debug_messages(jcan, monkeypatch):
    """The CAN messages are only logged if there is a handler that outputs them."""

    records: list[logging.LogRecord] = []

    class ListHandler(logging.Handler):
        def emit(self, record):
            records.append(record)

    async def send():
        records.clear()
        command = GetStatus(1, timeout=1)
        jcan.send_messages(command)
        await jcan._process_reply_queue(
            make_message(1, CommandID.GET_STATUS, uid=command.message_uids[0])
        )
        await command
        return "\n".join(record.getMessage() for record in records)

    handler = ListHandler(level=logging.DEBUG)
    monkeypatch.setattr(can_module.can_log, "handlers", [handler])

    output = await send()
    assert "sending message with arbitration_id=" in output
    assert "queuing reply UID=" in output
    assert "positioner 1 replied with" in output
    assert "finished command with status 'DONE'" in output

    handler.setLevel(logging.ERROR)
    assert await send() == ""


async def test_process_reply_command_id_zero(jcan, mocker):
    warning = mocker.patch.object(can_module.can_log, "warning")

    await jcan._process_reply_queue(Message(arbitration_id=1 << 25))

    warning.assert_called_once()
    assert "command_id=0" in warning.call_args.args[0]


async def test_process_reply_collision(jcan):
    message = make_message(5, CommandID.COLLISION_DETECTED)

    # Without FPS nothing happens.
    jcan.fps = None
    await jcan._process_reply_queue(message)

    fps = MagicMock()
    fps.lock = AsyncMock()
    jcan.fps = fps

    # If the FPS is already locked, ignore the collision.
    fps.locked = True
    await jcan._process_reply_queue(message)
    fps.lock.assert_not_called()

    fps.locked = False
    await jcan._process_reply_queue(message)
    fps.lock.assert_called_once_with(by=[5])


async def test_refresh_running_commands(jcan):
    done = GetStatus(1, timeout=1)
    running = GetActualPosition(1, timeout=1)

    jcan.send_messages(done)
    jcan.send_messages(running)
    done.cancel()

    jcan.refresh_running_commands()

    assert list(jcan.running_commands.values()) == [running]

    running.cancel()


# CAN@net


@pytest.fixture()
async def cannet(fake_interface, monkeypatch):
    monkeypatch.setitem(INTERFACES, "cannet", INTERFACES["fake_multibus"])

    instance = CANnetInterface("cannet", ["a", "b"], interface_args={"buses": [1, 2]})
    await instance.start()

    yield instance

    instance.stop()
    await asyncio.sleep(0)


def device_message(interface, text: str):
    msg = CANNetMessage(arbitration_id=0, timestamp=time.time(), data=text.encode())
    msg.interface = interface
    msg.bus = None

    return msg


async def test_cannet_no_interfaces(fake_interface, monkeypatch):
    monkeypatch.setitem(INTERFACES, "cannet", INTERFACES["fake_multibus"])

    instance = CANnetInterface("cannet", ["a"], interface_args={"open_result": False})
    await instance.start()

    assert instance.interfaces == []
    assert instance.device_status_poller is None

    instance.stop()


async def test_cannet_device_status(cannet):
    iface1 = cannet.interfaces[1]

    for text in [
        "R CAN@net NT 420",
        "R V1.2.3",
        "R CAN 1 --b-- 10",
        "E 2 Some event",
        "R ok",
        "unknown message",
    ]:
        await cannet._process_reply_queue(device_message(iface1, text))

    status = cannet.device_status

    assert status[1]["name"] == "CAN@net NT 420"
    assert status[1]["version"] == "1.2.3"
    assert status[1][1]["status"] == "--b--"
    assert status[1][1]["buffer"] == 10
    assert status[1][1]["bus_off"] is False
    assert status[1][1]["data_overrun_detected"] is True
    assert status[1]["events"][2][0]["event"] == "Some event"

    assert 0 not in status


async def test_cannet_device_status_poller_not_running(cannet):
    await cannet.device_status_poller.stop()

    with pytest.raises(ValueError, match="poller is not running"):
        _ = cannet.device_status


async def test_cannet_device_error(cannet):
    iface = cannet.interfaces[0]
    cannet.handle_device_message(device_message(iface, "R ERR 12 invalid port"))

    error = cannet.device_status[0]["errors"][0]
    assert error["error_code"] == "12"
    assert error["error_description"] == "invalid port"


async def test_cannet_device_ok_with_terminator(cannet):
    iface = cannet.interfaces[0]
    cannet.handle_device_message(device_message(iface, "R OK\r\n"))

    assert "errors" not in cannet.device_status[0]


async def test_cannet_get_device_status(cannet):
    cannet._get_device_status()

    for interface in cannet.interfaces:
        assert "CAN 1 STATUS" in interface.written
        assert "CAN 2 STATUS" in interface.written


async def test_cannet_reply_queue(cannet, mocker):
    process_reply = mocker.patch.object(JaegerCAN, "_process_reply_queue")

    message = make_message(1, CommandID.GET_STATUS, uid=1)
    await cannet._process_reply_queue(message)

    process_reply.assert_called_once_with(message)


def test_response_code_mask():
    # Sanity check of the identifier encoding used by the replies.
    arbitration_id = get_identifier(
        3,
        int(CommandID.GET_STATUS),
        uid=5,
        response_code=ResponseCode.INVALID_TRAJECTORY,
    )

    from jaeger.utils import parse_identifier

    assert parse_identifier(arbitration_id) == (
        3,
        CommandID.GET_STATUS,
        5,
        ResponseCode.INVALID_TRAJECTORY,
    )
