#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_cmd_pollers.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio

import pytest


pytestmark = [pytest.mark.usefixtures("vpositioners"), pytest.mark.asyncio]


async def invoke(actor, command_str: str, timeout: float = 10):
    """Invokes a command and waits for it to finish, with a timeout."""

    return await asyncio.wait_for(actor.invoke_mock_command(command_str), timeout)


async def test_pollers_list(actor):
    command = await invoke(actor, "pollers list")
    assert command.status.did_succeed

    names = actor.mock_replies[-1]["text"].strip('"').split(",")
    assert sorted(names) == sorted(f"{name}*" for name in actor.fps.pollers.names)


async def test_pollers_list_stopped(actor):
    await actor.fps.pollers.stop()

    command = await invoke(actor, "pollers list")
    assert command.status.did_succeed

    names = actor.mock_replies[-1]["text"].strip('"').split(",")
    assert sorted(names) == sorted(actor.fps.pollers.names)


async def test_pollers_stop_start(actor):
    assert actor.fps.pollers.running

    command = await invoke(actor, "pollers stop")
    assert command.status.did_succeed
    assert not any(poller.running for poller in actor.fps.pollers)

    command = await invoke(actor, "pollers start")
    assert command.status.did_succeed
    assert all(poller.running for poller in actor.fps.pollers)


async def test_pollers_stop_start_one(actor):
    name = actor.fps.pollers.names[0]

    command = await invoke(actor, f"pollers stop {name}")
    assert command.status.did_succeed
    assert not actor.fps.pollers[name].running

    command = await invoke(actor, f"pollers start {name}")
    assert command.status.did_succeed
    assert actor.fps.pollers[name].running


@pytest.mark.parametrize("action", ["stop", "start"])
async def test_pollers_unknown(actor, action):
    command = await invoke(actor, f"pollers {action} bad_poller")
    assert command.status.did_fail

    errors = [reply["error"] for reply in actor.mock_replies if "error" in reply]
    assert errors == ['"poller not found."']
