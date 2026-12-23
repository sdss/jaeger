#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_ieb.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from drift import DriftError

from jaeger import config
from jaeger.ieb import IEB


@pytest.fixture()
async def ieb():
    yield IEB.create(config["ieb"]["config"])


@pytest.mark.parametrize(
    "status, result",
    [(["open"] * 6, False), (["open", "closed"] + ["open"] * 4, True)],
)
async def test_fps_is_on(ieb: IEB, mocker, status, result):
    data = {f"PS{i + 1}": (value, None) for i, value in enumerate(status)}
    mocker.patch.object(ieb, "read_category", AsyncMock(return_value=data))

    assert await ieb.fps_is_on() is result


async def test_fps_is_on_fails(ieb: IEB, mocker):
    mocker.patch.object(ieb, "read_category", AsyncMock(side_effect=DriftError()))

    assert await ieb.fps_is_on() is False


async def test_fps_is_on_server(ieb: IEB, ieb_server):
    # Read from the simulated server without hiding connection errors.
    data = await ieb.read_category("power_sextant")
    assert len(data) > 0

    assert await ieb.fps_is_on() is False
