#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_cmd_alerts.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import pytest


pytestmark = [pytest.mark.usefixtures("vpositioners"), pytest.mark.asyncio]


async def test_alerts_status(actor):
    actor.alerts.keywords["alert_fps_flow"] = True

    command = await actor.invoke_mock_command("alerts status")
    assert command.status.did_succeed

    reply = actor.mock_replies[-1]
    assert reply["alert_fps_flow"] == "1"
    assert reply["alert_dew_point"] == "0"
    assert all(key in reply for key in actor.alerts.keywords)


async def test_alerts_reset(actor):
    actor.alerts.keywords["alert_fps_flow"] = True
    actor.alerts.keywords["alert_dew_point"] = True

    command = await actor.invoke_mock_command("alerts reset")
    assert command.status.did_succeed

    assert not any(actor.alerts.keywords.values())

    reply = actor.mock_replies[-1]
    assert reply["alert_fps_flow"] == "0"
    assert reply["alert_dew_point"] == "0"
