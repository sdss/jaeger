#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_cmd_chiller.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio

import pytest


pytestmark = [pytest.mark.usefixtures("vpositioners"), pytest.mark.asyncio]


async def invoke(actor, command_str: str, timeout: float = 20):
    """Invokes a command and waits for it to finish, with a timeout."""

    return await asyncio.wait_for(actor.invoke_mock_command(command_str), timeout)


def get_errors(actor) -> list[str]:
    """Returns the error keywords output by the actor."""

    return [reply["error"] for reply in actor.mock_replies if "error" in reply]


@pytest.fixture(autouse=True)
def fast_chiller(fast_sleep):
    fast_sleep("jaeger.actor.commands.chiller")


@pytest.fixture()
def mock_chiller(mocker):
    """Mocks the chiller Modbus device."""

    values = {
        "DISPLAY_VALUE": 5.123,
        "TEMPERATURE_USER_SETPOINT": 4.96,
        "STATUS_FLUID_FLOW": 10.04,
        "FLOW_USER_SETPOINT": 10.0,
    }

    async def read_device(name: str):
        return (values[name], None)

    chiller = mocker.MagicMock()
    chiller.read_device = mocker.AsyncMock(side_effect=read_device)

    mocker.patch("jaeger.actor.commands.chiller.Chiller.create", return_value=chiller)

    return chiller


@pytest.fixture()
def chiller_bot(actor, mocker):
    """Adds a mock chiller bot to the actor."""

    bot = mocker.MagicMock()
    bot.stop = mocker.AsyncMock()
    bot.restart = mocker.AsyncMock()

    actor.chiller = bot

    yield bot

    actor.chiller = None


@pytest.fixture()
def mock_send_command(actor, mocker):
    """Mocks sending commands to other actors."""

    return mocker.patch.object(actor, "send_command", new_callable=mocker.AsyncMock)


# status


async def test_chiller_status(actor, mock_chiller):
    command = await invoke(actor, "chiller status")
    assert command.status.did_succeed

    reply = next(reply for reply in actor.mock_replies if "chiller_flow_value" in reply)
    assert reply["chiller_temperature_value"] == "5.1"
    assert reply["chiller_temperature_setpoint"] == "5.0"
    assert reply["chiller_flow_value"] == "10.0"
    assert reply["chiller_flow_setpoint"] == "10.0"


async def test_chiller_status_no_chiller(actor, mocker):
    mocker.patch("jaeger.actor.commands.chiller.Chiller.create", return_value=None)

    command = await invoke(actor, "chiller status")
    assert command.status.did_fail

    assert "Cannot access the chiller" in get_errors(actor)[0]


async def test_chiller_status_retry(actor, mock_chiller):
    side_effect = mock_chiller.read_device.side_effect
    mock_chiller.read_device.side_effect = [RuntimeError("Modbus error")] + [
        await side_effect(name)
        for name in [
            "DISPLAY_VALUE",
            "TEMPERATURE_USER_SETPOINT",
            "STATUS_FLUID_FLOW",
            "FLOW_USER_SETPOINT",
        ]
    ]

    command = await invoke(actor, "chiller status")
    assert command.status.did_succeed

    assert mock_chiller.read_device.call_count == 5


async def test_chiller_status_timeout(actor, mock_chiller):
    mock_chiller.read_device.side_effect = RuntimeError("Modbus error")

    command = await invoke(actor, "chiller status")
    assert command.status.did_fail

    assert "Timed out" in get_errors(actor)[0]
    assert mock_chiller.read_device.call_count == 10


# disable


async def test_chiller_disable(actor, chiller_bot):
    command = await invoke(actor, "chiller disable")
    assert command.status.did_succeed

    chiller_bot.stop.assert_awaited_once()


async def test_chiller_disable_no_bot(actor):
    assert actor.chiller is None

    command = await invoke(actor, "chiller disable")
    assert command.status.did_fail

    assert "not running" in get_errors(actor)[0]


# set


@pytest.mark.parametrize(
    "mode,value,expected",
    [
        ("temperature", "5", 5.0),
        ("flow", "12.5", 12.5),
        ("temperature", "auto", True),
        ("flow", "disable", False),
    ],
)
async def test_chiller_set(
    actor, chiller_bot, mock_send_command, mode, value, expected
):
    command = await invoke(actor, f"chiller set {mode} {value}")
    assert command.status.did_succeed

    assert getattr(chiller_bot, mode) == expected
    chiller_bot.restart.assert_awaited_once()

    mock_send_command.assert_awaited_once()
    assert mock_send_command.call_args.args[:2] == ("jaeger", "chiller status")


@pytest.mark.xfail(
    reason="chiller.py set(): the value is validated case-insensitively "
    "(value.lower() in ['disable', 'auto']) but compared case-sensitively "
    "(value == 'auto'), so 'AUTO' sets the chiller temperature to the string "
    "'AUTO' instead of True.",
    strict=True,
)
async def test_chiller_set_auto_uppercase(actor, chiller_bot, mock_send_command):
    command = await invoke(actor, "chiller set temperature AUTO")
    assert command.status.did_succeed

    assert chiller_bot.temperature is True


@pytest.mark.parametrize(
    "mode,value,error",
    [
        ("temperature", "abc", "Invalid value"),
        ("temperature", "0.05", "Minimum temperature"),
        ("flow", "0.05", "Invalid flow rate"),
        ("flow", "20", "Invalid flow rate"),
    ],
)
async def test_chiller_set_invalid(actor, chiller_bot, mode, value, error):
    command = await invoke(actor, f"chiller set {mode} {value}")
    assert command.status.did_fail

    assert error in get_errors(actor)[0]
    chiller_bot.restart.assert_not_called()


async def test_chiller_set_invalid_mode(actor, chiller_bot):
    command = await invoke(actor, "chiller set pressure 5")
    assert command.status.did_fail


async def test_chiller_set_no_bot(actor):
    command = await invoke(actor, "chiller set temperature 5")
    assert command.status.did_fail

    assert "does not exist" in get_errors(actor)[0]
