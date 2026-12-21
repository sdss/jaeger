#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_cmd_disable.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio

import pytest

from jaeger import config


pytestmark = [pytest.mark.usefixtures("vpositioners"), pytest.mark.asyncio]


async def invoke(actor, command_str: str, timeout: float = 10):
    """Invokes a command and waits for it to finish, with a timeout."""

    return await asyncio.wait_for(actor.invoke_mock_command(command_str), timeout)


@pytest.fixture()
def disabled_config(monkeypatch):
    """Sets permanently disabled and offline positioners in the configuration."""

    monkeypatch.setitem(config["fps"], "disabled_positioners", [4])
    monkeypatch.setitem(config["fps"], "offline_positioners", {5: [10.0, 170.0]})

    yield config


async def test_disable(actor):
    command = await invoke(actor, "disable 1 2")
    assert command.status.did_succeed

    assert actor.fps[1].disabled and actor.fps[2].disabled
    assert not actor.fps[3].disabled
    assert {1, 2} <= actor.fps.disabled

    reply = actor.mock_replies[-1]
    assert reply["permanently_disabled"] == ""
    assert reply["manually_disabled"] == "1,2"


async def test_disable_no_positioners(actor):
    actor.fps[3].disabled = True

    command = await invoke(actor, "disable")
    assert command.status.did_succeed

    assert actor.mock_replies[-1]["manually_disabled"] == "3"


async def test_disable_already_disabled(actor):
    actor.fps[1].disabled = True

    command = await invoke(actor, "disable 1")
    assert command.status.did_succeed

    warnings = [reply for reply in actor.mock_replies if reply.flag == "w"]
    assert any("already disabled" in reply.get("text", "") for reply in warnings)


async def test_disable_unknown_positioner(actor):
    command = await invoke(actor, "disable 1 100")
    assert command.status.did_fail

    assert "100 is not in the array" in actor.mock_replies[-1]["error"]


async def test_disable_permanently_disabled(actor, disabled_config):
    actor.fps[4].disabled = True
    actor.fps[5].offline = True
    actor.fps[2].offline = True

    command = await invoke(actor, "disable 1")
    assert command.status.did_succeed

    reply = actor.mock_replies[-1]
    assert reply["permanently_disabled"] == "4,5"
    assert reply["manually_disabled"] == "1,2"

    # The configuration has not been modified.
    assert config["fps"]["disabled_positioners"] == [4]


async def test_enable(actor):
    actor.fps[1].disabled = True
    actor.fps[2].offline = True

    command = await invoke(actor, "enable 1")
    assert command.status.did_succeed
    assert actor.fps[1].disabled is False

    command = await invoke(actor, "enable 2")
    assert command.status.did_succeed
    assert actor.fps[2].offline is False


async def test_enable_not_disabled(actor):
    command = await invoke(actor, "enable 1")
    assert command.status.did_succeed

    warnings = [reply for reply in actor.mock_replies if reply.flag == "w"]
    assert any("is not disabled" in reply.get("text", "") for reply in warnings)


async def test_enable_unknown_positioner(actor):
    command = await invoke(actor, "enable 100")
    assert command.status.did_fail

    assert "100 is not in the array" in actor.mock_replies[-1]["error"]


@pytest.mark.parametrize("pid", [4, 5])
async def test_enable_permanently_disabled(actor, disabled_config, pid):
    actor.fps[pid].disabled = True

    command = await invoke(actor, f"enable {pid}")
    assert command.status.did_fail

    assert "permanently disabled" in actor.mock_replies[-1]["error"]
    assert actor.fps[pid].disabled is True


@pytest.mark.xfail(
    reason="disable.py enable(): 'permanently_disabled' is not copied before "
    "extending it with the offline positioners, so the command appends the "
    "offline positioner IDs to config['fps']['disabled_positioners'].",
    strict=True,
)
async def test_enable_does_not_modify_config(actor, disabled_config):
    actor.fps[1].disabled = True

    command = await invoke(actor, "enable 1")
    assert command.status.did_succeed

    assert config["fps"]["disabled_positioners"] == [4]
