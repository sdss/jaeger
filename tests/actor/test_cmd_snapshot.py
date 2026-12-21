#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_cmd_snapshot.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import pytest


pytestmark = [pytest.mark.usefixtures("vpositioners"), pytest.mark.asyncio]


@pytest.mark.parametrize("path", [None, "/tmp/my_snapshot.pdf"])
async def test_snapshot(actor, mocker, path):
    save_snapshot = mocker.patch.object(
        actor.fps,
        "save_snapshot",
        return_value=path or "/tmp/fps_snapshot_0001.pdf",
    )

    command_str = "snapshot" if path is None else f"snapshot {path}"
    command = await actor.invoke_mock_command(command_str)

    assert command.status.did_succeed
    save_snapshot.assert_awaited_once_with(path, write_to_actor=False)
    assert actor.mock_replies[-1]["snapshot"] == (path or "/tmp/fps_snapshot_0001.pdf")


async def test_snapshot_fails(actor, mocker):
    mocker.patch.object(
        actor.fps,
        "save_snapshot",
        side_effect=RuntimeError("plotting failed"),
    )

    command = await actor.invoke_mock_command("snapshot")

    assert command.status.did_fail
    assert "plotting failed" in actor.mock_replies[-1]["error"]
