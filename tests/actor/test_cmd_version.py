#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_cmd_version.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import builtins
import sys

import pytest

from jaeger import __version__


pytestmark = [pytest.mark.usefixtures("vpositioners"), pytest.mark.asyncio]


def get_keyword(actor, keyword: str) -> list:
    """Returns all the values of a keyword in the actor replies."""

    return [reply[keyword] for reply in actor.mock_replies if keyword in reply]


async def test_version(actor, mocker):
    fps_calibrations = mocker.MagicMock()
    fps_calibrations.get_version.return_value = "1.2.3"
    mocker.patch.dict(sys.modules, {"fps_calibrations": fps_calibrations})

    command = await actor.invoke_mock_command("version")

    assert command.status.did_succeed
    assert get_keyword(actor, "version") == [__version__]
    assert len(get_keyword(actor, "kaiju_version")) == 1
    assert len(get_keyword(actor, "coordio_version")) == 1
    assert get_keyword(actor, "fps_calibrations_version") == ["1.2.3"]


async def test_version_no_fps_calibrations(actor, mocker):
    real_import = builtins.__import__

    def mock_import(name, *args, **kwargs):
        if name == "fps_calibrations":
            raise ImportError("No module named 'fps_calibrations'")
        return real_import(name, *args, **kwargs)

    mocker.patch.object(builtins, "__import__", side_effect=mock_import)

    command = await actor.invoke_mock_command("version")

    assert command.status.did_succeed
    assert get_keyword(actor, "fps_calibrations_version") == []
    assert any(
        reply.flag == "w" and "fps_calibrations" in reply.get("text", "")
        for reply in actor.mock_replies
    )
