#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_ieb.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from drift import Drift, DriftError

from jaeger import config
from jaeger.exceptions import JaegerUserWarning
from jaeger.ieb import FVC_IEB, IEB, Chiller, _get_category_data


# jaeger.ieb is shadowed by the actor command group with the same name.
ieb_module = importlib.import_module("jaeger.ieb")


@pytest.fixture()
async def ieb(ieb_config_file: str):
    yield IEB.create(ieb_config_file)


@pytest.fixture()
async def ieb_online(ieb_server, ieb_port: int):
    """Waits until the simulated IEB server accepts connections."""

    for _ in range(100):
        try:
            _, writer = await asyncio.open_connection("127.0.0.1", ieb_port)
        except OSError:
            await asyncio.sleep(0.01)
        else:
            writer.close()
            await writer.wait_closed()
            break


async def test_create_relative_path():
    ieb = IEB.create("etc/ieb_APO.yaml")

    assert isinstance(ieb, IEB)
    assert ieb.disabled is False
    assert "temperature" in ieb.get_categories()


@pytest.mark.xfail(
    reason="IEB.create() without a path reads config['files']['ieb_config'], "
    "which is not defined in the site configuration (evaluates to None) and "
    "raises TypeError; the IEB configuration is in config['ieb']['config'].",
    strict=True,
)
async def test_create_default():
    assert isinstance(IEB.create(), IEB)


async def test_create_fvc_ieb():
    fvc_ieb = FVC_IEB.create()

    assert isinstance(fvc_ieb, FVC_IEB)
    assert len(fvc_ieb.modules) > 0


async def test_create_chiller():
    chiller = Chiller.create()

    assert isinstance(chiller, Chiller)
    assert chiller.get_device("TEMPERATURE_USER_SETPOINT") is not None


async def test_create_chiller_no_config(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setitem(config["chiller"], "config", None)

    with pytest.warns(JaegerUserWarning, match="Chiller configuration missing"):
        assert Chiller.create() is None


async def test_get_categories(ieb: IEB):
    categories = ieb.get_categories()

    assert None not in categories
    assert {"temperature", "power_sextant", "power_gfa", "flow"} <= categories

    # Cached.
    assert ieb.get_categories() is categories


async def test_disabled(ieb: IEB):
    ieb.disabled = True

    with pytest.raises(DriftError, match="IEB is disabled"):
        async with ieb:
            pass

    ieb._n_failures = 3
    ieb.enable()

    assert ieb.disabled is False
    assert ieb._n_failures == 0


async def test_connect_retries(ieb: IEB, mocker):
    aenter = mocker.patch.object(
        Drift,
        "__aenter__",
        side_effect=[DriftError(), DriftError(), None],
    )
    aexit = mocker.patch.object(Drift, "__aexit__", return_value=None)

    async with ieb:
        pass

    assert aenter.await_count == 3
    aexit.assert_awaited_once()


async def test_connect_fails(ieb: IEB, mocker):
    aenter = mocker.patch.object(Drift, "__aenter__", side_effect=DriftError())

    with pytest.raises(DriftError, match="Failed connecting to the IEB"):
        async with ieb:
            pass

    assert aenter.await_count == IEB.MAX_RETRIES


async def test_get_status(ieb: IEB, mocker):
    async def read_category(category: str):
        if category == "power_sextant":
            return {"DO1.PS1": ("closed", None), "DO1.PS2": ("open", None)}
        elif category == "temperature":
            return {"ANALOG1.T3": (12.5, "degC")}
        return {}

    mocker.patch.object(ieb, "read_category", side_effect=read_category)

    status = await ieb.get_status()

    assert status == {"DO1.PS1": True, "DO1.PS2": False, "ANALOG1.T3": 12.5}


async def test_get_status_server(ieb: IEB, ieb_online):
    status = await ieb.get_status()

    # All the coils in the simulator are False, so normally open relays (PS)
    # are open and normally closed ones (CM) are closed.
    assert status["do1.ps1"] is False
    assert status["do1.cm1"] is True
    assert isinstance(status["analog1.t3"], float)
    assert all(isinstance(value, (bool, float, int)) for value in status.values())


async def test_get_category_data(ieb: IEB, ieb_online):
    schema = {
        "properties": {
            "test_category": {
                "items": [
                    {"title": "PS1", "type": "boolean"},
                    {"title": "CM1", "type": "boolean"},
                    {"title": "T3", "type": "number"},
                    {"title": "RTD1", "type": "number", "multipleOf": 0.1},
                    {"title": "FLOW1", "type": "integer"},
                    {"title": "LED1", "type": "string"},
                ]
            }
        }
    }

    command = SimpleNamespace(
        actor=SimpleNamespace(
            fps=SimpleNamespace(ieb=ieb),
            model=SimpleNamespace(schema=schema),
        )
    )

    data = await _get_category_data(command, "test_category")

    # PS1 is a normally open relay and CM1 a normally closed one. All the
    # coils in the simulator are False.
    assert data[0] is False
    assert data[1] is True

    assert isinstance(data[2], float)
    assert data[3] == round(data[3], 1)
    assert isinstance(data[4], int)
    assert len(data) == 6


@pytest.mark.parametrize("status, result", [([False] * 6, False), ([True], True)])
async def test_fps_is_on(ieb: IEB, mocker, status, result):
    mocker.patch.object(ieb_module, "_get_category_data", return_value=status)

    assert await ieb.fps_is_on() is result


async def test_fps_is_on_fails(ieb: IEB, mocker):
    mocker.patch.object(
        ieb_module,
        "_get_category_data",
        AsyncMock(side_effect=DriftError()),
    )

    assert await ieb.fps_is_on() is False


@pytest.mark.xfail(
    reason="IEB.fps_is_on() passes the IEB instance to _get_category_data(), "
    "which expects an actor command, raising AttributeError.",
    strict=True,
)
async def test_fps_is_on_server(ieb: IEB, ieb_online):
    assert await ieb.fps_is_on() is False
