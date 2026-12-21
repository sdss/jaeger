#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_cmd_can.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio

import pytest


pytestmark = [pytest.mark.usefixtures("vpositioners"), pytest.mark.asyncio]


async def invoke(actor, command_str: str, timeout: float = 10):
    """Invokes a command and waits for it to finish, with a timeout."""

    return await asyncio.wait_for(actor.invoke_mock_command(command_str), timeout)


async def test_can_disconnect(actor, mocker):
    can_stop = mocker.patch.object(actor.fps.can, "stop")

    command = await invoke(actor, "can disconnect")
    assert command.status.did_succeed

    can_stop.assert_called_once()
    assert "disconnected" in actor.mock_replies[-1]["text"]


async def test_can_connect(actor, mocker):
    can_stop = mocker.patch.object(actor.fps.can, "stop")
    start_can = mocker.patch.object(actor.fps, "start_can")

    pid_lock = mocker.MagicMock()
    actor.fps.pid_lock = pid_lock

    command = await invoke(actor, "can connect")
    assert command.status.did_succeed

    can_stop.assert_called_once()
    start_can.assert_awaited_once()

    pid_lock.close.assert_called_once()
    assert actor.fps.pid_lock is None

    assert "reconnected" in actor.mock_replies[-1]["text"]


async def test_can_connect_no_can(actor, mocker):
    start_can = mocker.patch.object(actor.fps, "start_can")

    mocker.patch.object(actor.fps, "can", None)
    actor.fps.pid_lock = None

    command = await invoke(actor, "can connect")
    assert command.status.did_succeed

    start_can.assert_awaited_once()
