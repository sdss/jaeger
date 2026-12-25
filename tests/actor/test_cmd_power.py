#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_cmd_power.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio

import pytest

from clu.testing import TestCommand

from jaeger import config
from jaeger.actor.commands.power import _power_sequence, switch


pytestmark = [pytest.mark.usefixtures("vpositioners"), pytest.mark.asyncio]


async def invoke(actor, command_str: str, timeout: float = 20):
    """Invokes a command and waits for it to finish, with a timeout."""

    return await asyncio.wait_for(actor.invoke_mock_command(command_str), timeout)


def get_errors(actor) -> list[str]:
    """Returns the error keywords output by the actor."""

    return [reply["error"] for reply in actor.mock_replies if "error" in reply]


def get_texts(actor, flag: str | None = None) -> list[str]:
    """Returns the text keywords output by the actor."""

    return [
        reply["text"]
        for reply in actor.mock_replies
        if "text" in reply and (flag is None or reply.flag == flag)
    ]


async def is_closed(fps, device: str) -> bool:
    """Returns `True` if a relay is closed (on)."""

    return (await fps.ieb.get_device(device).read())[0] == "closed"


@pytest.fixture(autouse=True)
def fast_power(fast_sleep, vpositioners, actor, mocker):
    """Avoids waiting in the power commands and reinitialising the FPS."""

    fast_sleep("jaeger.actor.commands.power", max_delay=None)
    mocker.patch.object(actor.fps, "initialise")


@pytest.fixture()
def disabled_devices(monkeypatch):
    """Disables some IEB devices."""

    monkeypatch.setitem(config["ieb"], "disabled_devices", ["PS2", "CM3"])


@pytest.fixture()
def test_command(actor):
    """A command that can be passed directly to the power functions."""

    return TestCommand(commander_id=1, actor=actor)


# Individual devices


async def test_power_on_device(actor):
    assert not await is_closed(actor.fps, "PS1")

    command = await invoke(actor, "power on PS1")
    assert command.status.did_succeed

    assert await is_closed(actor.fps, "PS1")

    reply = [reply for reply in actor.mock_replies if "power_sextant" in reply][-1]
    assert reply["text"] == "\"Device 'PS1' is now 'on'.\""
    assert reply["power_sextant"].split(",")[0] == "T"


async def test_power_off_device(actor):
    await actor.fps.ieb.get_device("PS1").close()

    command = await invoke(actor, "power off PS1")
    assert command.status.did_succeed

    assert not await is_closed(actor.fps, "PS1")
    assert "\"Device 'PS1' is now 'off'.\"" in get_texts(actor)


async def test_power_on_several_devices(actor):
    command = await invoke(actor, "power on --delay 0.01 GFA1 GFA2")
    assert command.status.did_succeed

    assert await is_closed(actor.fps, "GFA1")
    assert await is_closed(actor.fps, "GFA2")


async def test_power_on_unknown_device(actor):
    command = await invoke(actor, "power on BADDEVICE")
    assert command.status.did_fail

    assert "Cannot find device 'BADDEVICE'" in get_errors(actor)[0]


async def test_power_on_not_output(actor):
    command = await invoke(actor, "power on RTD1")
    assert command.status.did_fail

    assert "is not an output" in get_errors(actor)[-1]


async def test_power_on_disabled_device(actor, disabled_devices):
    command = await invoke(actor, "power on PS2")
    assert command.status.did_succeed

    assert not await is_closed(actor.fps, "PS2")
    assert any("disabled. Skipping" in text for text in get_texts(actor, "w"))


async def test_power_on_disabled_device_force(actor, disabled_devices):
    command = await invoke(actor, "power on --force PS2")
    assert command.status.did_succeed

    assert await is_closed(actor.fps, "PS2")
    assert any("disabled but overriding" in text for text in get_texts(actor, "w"))


async def test_power_off_disabled_device(actor, disabled_devices):
    await actor.fps.ieb.get_device("PS2").close()

    command = await invoke(actor, "power off PS2")
    assert command.status.did_succeed

    assert not await is_closed(actor.fps, "PS2")


async def test_power_on_device_write_fails(actor, mocker):
    mocker.patch.object(
        actor.fps.ieb.get_device("PS1"),
        "close",
        side_effect=RuntimeError("Modbus error"),
    )

    command = await invoke(actor, "power on PS1")
    assert command.status.did_fail

    assert "Failed to set status of device 'PS1'" in get_errors(actor)[0]


# switch() options not exposed by the commands


async def test_switch_no_devices(actor, test_command):
    await switch(test_command, actor.fps, [])
    assert test_command.status.did_fail


@pytest.mark.parametrize("initial", [False, True])
async def test_switch_toggle(actor, test_command, initial):
    ps1 = actor.fps.ieb.get_device("PS1")
    await (ps1.close() if initial else ps1.open())

    await switch(test_command, actor.fps, ["PS1"], on=None)
    assert test_command.status.did_succeed

    assert await is_closed(actor.fps, "PS1") is not initial


async def test_switch_toggle_invalid_status(actor, test_command, mocker):
    mocker.patch.object(
        actor.fps.ieb.get_device("PS1"),
        "read",
        return_value=("unknown", None),
    )

    await switch(test_command, actor.fps, ["PS1"], on=None)
    assert test_command.status.did_fail


async def test_switch_cycle(actor, test_command, mocker):
    ps1 = actor.fps.ieb.get_device("PS1")
    await ps1.close()

    open_ = mocker.spy(ps1, "open")

    await switch(test_command, actor.fps, ["PS1"], cycle=True)
    assert test_command.status.did_succeed

    open_.assert_called_once()
    assert await is_closed(actor.fps, "PS1")


async def test_switch_cycle_fails(actor, test_command, mocker):
    ps1 = actor.fps.ieb.get_device("PS1")
    mocker.patch.object(ps1, "close", side_effect=RuntimeError("Modbus error"))

    await switch(test_command, actor.fps, ["PS1"], cycle=True)
    assert test_command.status.did_fail

    assert "back on" in test_command.replies[-1].message["error"]


# Power sequences


async def test_power_on_gfas(actor):
    command = await invoke(actor, "power on --gfas")
    assert command.status.did_succeed

    for device in ["PS1", "PS6", "GFA1", "GFA6", "NUC1", "CM1"]:
        assert await is_closed(actor.fps, device)

    actor.fps.initialise.assert_awaited_once()


async def test_power_on_already_on(actor):
    command = await invoke(actor, "power on")
    assert command.status.did_succeed

    actor.mock_replies.clear()

    command = await invoke(actor, "power on")
    assert command.status.did_succeed

    assert any("already powered on" in text for text in get_texts(actor, "d"))


async def test_power_on_disabled_devices(actor, disabled_devices):
    command = await invoke(actor, "power on")
    assert command.status.did_succeed

    assert not await is_closed(actor.fps, "PS2")
    assert await is_closed(actor.fps, "PS3")
    assert any("PS2 is disabled" in text for text in get_texts(actor, "w"))


async def test_power_on_sync_closed(actor):
    sync = actor.fps.ieb.get_device("SYNC")
    await sync.close()

    command = await invoke(actor, "power on")
    assert command.status.did_succeed

    assert not await is_closed(actor.fps, "SYNC")


async def test_power_on_sync_fails(actor, mocker):
    sync = actor.fps.ieb.get_device("SYNC")
    mocker.patch.object(sync, "read", return_value=("closed", None))

    command = await invoke(actor, "power on")
    assert command.status.did_fail

    assert "Failed opening SYNC line" in get_errors(actor)[0]


async def test_power_on_concurrent_fails(actor, mocker):
    cm1 = actor.fps.ieb.get_device("CM1")
    await cm1.open()
    mocker.patch.object(cm1, "write")

    command = await invoke(actor, "power on")
    assert command.status.did_fail

    assert "Failed powering on CM1" in get_errors(actor)[0]


@pytest.mark.parametrize("command_str", ["power on", "power off"])
async def test_power_ieb_disabled(actor, command_str):
    actor.fps.ieb.disabled = True

    command = await invoke(actor, command_str)
    assert command.status.did_fail

    assert "IEB is not conencted or is disabled" in get_errors(actor)[0]


@pytest.mark.parametrize("nucs", [False, True])
async def test_power_off_nucs(actor, nucs):
    for device in ["PS1", "GFA1", "NUC1"]:
        await actor.fps.ieb.get_device(device).close()

    command = await invoke(actor, "power off" + (" --nucs" if nucs else ""))
    assert command.status.did_succeed

    assert not await is_closed(actor.fps, "PS1")
    assert not await is_closed(actor.fps, "GFA1")
    assert await is_closed(actor.fps, "NUC1") is not nucs

    assert not actor.fps.pollers.running


async def test_power_off_fails(actor, mocker):
    ps1 = actor.fps.ieb.get_device("PS1")
    await ps1.close()
    mocker.patch.object(ps1, "write")

    command = await invoke(actor, "power off")
    assert command.status.did_fail

    assert "Failed powering off PS1" in get_errors(actor)[0]


async def test_power_sequence_invalid_relay(actor, test_command):
    result = await _power_sequence(test_command, actor.fps.ieb, ["PS1", 5])
    assert result is False

    assert test_command.status.did_fail
    assert "Invalid relay" in test_command.replies[-1].message["error"]


# Uncommanded positioner status


@pytest.mark.parametrize("mode", ["on", "off"])
async def test_power_outputs_positioner_status(actor, vpositioners, mode):
    """The status of all the positioners is broadcast after reinitialising."""

    fps = actor.fps
    pids = sorted(vpositioners)

    # Before initialising the FPS has the positioners from before the command.
    async def initialise():
        assert not any("positioner_status" in reply for reply in actor.mock_replies)
        if mode == "off":
            fps.clear()

    fps.initialise.side_effect = initialise

    command = await invoke(actor, f"power {mode}")
    assert command.status.did_succeed
    fps.initialise.assert_called_once()

    n_positioners = [rr for rr in actor.mock_replies if "n_positioners" in rr]
    status = [rr for rr in actor.mock_replies if "positioner_status" in rr]

    expected = pids if mode == "on" else []
    assert [rr["n_positioners"] for rr in n_positioners] == [str(len(expected))]
    assert [int(rr["positioner_status"].split(",")[0]) for rr in status] == expected

    # The replies are not associated with the command.
    for reply in n_positioners + status:
        assert reply.user_id == 0
        assert reply.command_id == 0


async def test_power_device_no_positioner_status(actor):
    """Powering a single device does not reinitialise or output the positioners."""

    command = await invoke(actor, "power on PS1")
    assert command.status.did_succeed

    assert not any("positioner_status" in reply for reply in actor.mock_replies)
