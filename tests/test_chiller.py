#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_chiller.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
import importlib
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from drift import DriftError

from jaeger import config
from jaeger.chiller import ChillerBot
from jaeger.ieb import IEB, Chiller


# jaeger.chiller is shadowed by the actor command group with the same name.
chiller_module = importlib.import_module("jaeger.chiller")


class FakeReadings(dict):
    """Replaces ``Drift.read_device`` returning values from a dictionary."""

    async def __call__(self, name: str, adapt: bool = True):
        value = self[name]
        if isinstance(value, Exception):
            raise value
        return (value, None) if adapt else value


class NoSleepAsyncio:
    """Proxy to `asyncio` in which ``sleep`` does not wait."""

    def __init__(self):
        self.delays: list[float] = []

    def __getattr__(self, name: str):
        return getattr(asyncio, name)

    async def sleep(self, delay: float, *args):
        self.delays.append(delay)
        await asyncio.sleep(0)


@pytest.fixture()
def no_sleep(monkeypatch: pytest.MonkeyPatch):
    fake = NoSleepAsyncio()
    monkeypatch.setattr(chiller_module, "asyncio", fake)
    return fake


@pytest.fixture()
async def ieb(ieb_config_file: str, monkeypatch: pytest.MonkeyPatch):
    ieb = IEB.create(ieb_config_file)

    # Ambient temperature of 20 degC and dew point of 10 degC.
    monkeypatch.setattr(
        ieb,
        "read_device",
        FakeReadings({"T3": 20.0, "RTD6": 20.0, "RH3": 50.0}),
    )
    monkeypatch.setattr(ieb, "fps_is_on", AsyncMock(return_value=True))

    yield ieb


@pytest.fixture()
async def chiller():
    chiller = Chiller.create()
    assert chiller is not None

    for name in ["TEMPERATURE_USER_SETPOINT", "FLOW_USER_SETPOINT"]:
        device = chiller.get_device(name)
        device.read = AsyncMock(return_value=(0.0, None))
        device.write = AsyncMock(return_value=True)

    yield chiller


def setpoint_device(chiller: Chiller) -> MagicMock:
    return chiller.get_device("TEMPERATURE_USER_SETPOINT")  # type: ignore


def flow_device(chiller: Chiller) -> MagicMock:
    return chiller.get_device("FLOW_USER_SETPOINT")  # type: ignore


@pytest.fixture()
def make_bot(ieb: IEB, monkeypatch: pytest.MonkeyPatch, no_sleep: NoSleepAsyncio):
    def _make_bot(temperature=False, flow=False, ieb_instance: IEB | None = ieb):
        monkeypatch.setitem(config["chiller"], "temperature", temperature)
        monkeypatch.setitem(config["chiller"], "flow", flow)

        bot = ChillerBot(SimpleNamespace(ieb=ieb_instance))  # type: ignore
        bot.notify = MagicMock()

        return bot

    return _make_bot


def notified(bot: ChillerBot, level: int) -> list[str]:
    assert isinstance(bot.notify, MagicMock)

    messages = []
    for call in bot.notify.call_args_list:
        msg_level = call.kwargs.get(
            "level", call.args[1] if len(call.args) > 1 else None
        )
        if msg_level == level:
            messages.append(call.args[0])

    return messages


def test_init(make_bot):
    bot = make_bot(temperature=12.0, flow=5)

    assert bot.temperature == 12.0
    assert bot.flow == 5


@pytest.mark.parametrize("temperature", [False, None])
async def test_set_temperature_disabled(make_bot, chiller: Chiller, temperature):
    bot = make_bot(temperature=temperature)
    bot.temperature = temperature

    await bot._set_temperature(chiller)

    setpoint_device(chiller).read.assert_not_called()
    setpoint_device(chiller).write.assert_not_called()


@pytest.mark.parametrize("current, write", [(10.0, False), (10.05, False), (12, True)])
async def test_set_temperature_fixed(make_bot, chiller: Chiller, current, write):
    bot = make_bot(temperature=10.0)
    setpoint_device(chiller).read.return_value = (current, "degC")

    await bot._set_temperature(chiller)

    if write:
        setpoint_device(chiller).write.assert_awaited_once_with(100)
    else:
        setpoint_device(chiller).write.assert_not_called()


async def test_set_temperature_auto_no_ieb(make_bot, chiller: Chiller):
    bot = make_bot(temperature="auto", ieb_instance=None)

    await bot._set_temperature(chiller)

    setpoint_device(chiller).read.assert_not_called()


async def test_set_temperature_auto_ieb_disabled(make_bot, chiller: Chiller, ieb):
    bot = make_bot(temperature="auto")
    ieb.disabled = True

    await bot._set_temperature(chiller)

    setpoint_device(chiller).read.assert_not_called()


@pytest.mark.parametrize(
    "ambient, rh, current, expected",
    [
        (20.0, 50.0, 0.0, 14.0),  # Dew point 10 degC -> minimum of 14 degC.
        (25.0, 80.0, 0.0, 24.0),  # Dew point 21 degC -> 24 degC.
        (20.0, 86.5, 0.0, 20.5),  # Dew point 17.3 degC -> 20.3 -> rounded 20.5.
        (20.0, 50.0, 14.0, None),  # Already at the right set point.
    ],
)
async def test_set_temperature_auto(
    make_bot,
    chiller: Chiller,
    ieb: IEB,
    ambient: float,
    rh: float,
    current: float,
    expected: float | None,
):
    bot = make_bot(temperature="auto")

    ieb.read_device.update({"T3": ambient, "RTD6": ambient, "RH3": rh})  # type: ignore
    setpoint_device(chiller).read.return_value = (current, "degC")

    await bot._set_temperature(chiller)

    if expected is None:
        setpoint_device(chiller).write.assert_not_called()
    else:
        setpoint_device(chiller).write.assert_awaited_once_with(int(expected * 10))


@pytest.mark.parametrize("ambient, fps_on", [(15.0, True), (20.0, False)])
async def test_set_temperature_auto_no_change(
    make_bot,
    chiller: Chiller,
    ieb: IEB,
    ambient: float,
    fps_on: bool,
):
    # If the FPS is off or the ambient temperature is low the set point is
    # not changed.

    bot = make_bot(temperature="auto")

    ieb.read_device.update({"T3": ambient, "RTD6": ambient})  # type: ignore
    ieb.fps_is_on.return_value = fps_on  # type: ignore

    await bot._set_temperature(chiller)

    setpoint_device(chiller).read.assert_awaited_once()
    setpoint_device(chiller).write.assert_not_called()
    assert notified(bot, logging.ERROR) == []


@pytest.mark.parametrize("ambient, rtd6", [(31.0, 31.0), (20.0, 5.0)])
async def test_set_temperature_auto_suspicious(
    make_bot,
    chiller: Chiller,
    ieb: IEB,
    ambient: float,
    rtd6: float,
):
    bot = make_bot(temperature="auto")

    ieb.read_device.update({"T3": ambient, "RTD6": rtd6})  # type: ignore

    await bot._set_temperature(chiller)

    setpoint_device(chiller).write.assert_not_called()

    warnings = notified(bot, logging.WARNING)
    assert len(warnings) == 1
    assert "Suspicious ambient temperature" in warnings[0]


async def test_set_temperature_retries(
    make_bot,
    chiller: Chiller,
    no_sleep: NoSleepAsyncio,
):
    bot = make_bot(temperature=10.0)

    device = setpoint_device(chiller)
    device.read.side_effect = [DriftError("failed"), (12.0, "degC")]

    await bot._set_temperature(chiller)

    assert device.read.await_count == 2
    device.write.assert_awaited_once_with(100)
    assert no_sleep.delays == [2]
    assert notified(bot, logging.ERROR) == []


async def test_set_temperature_fails(
    make_bot,
    chiller: Chiller,
    no_sleep: NoSleepAsyncio,
):
    bot = make_bot(temperature=10.0)

    device = setpoint_device(chiller)
    device.read.side_effect = DriftError("failed")

    await bot._set_temperature(chiller)

    assert device.read.await_count == 10
    device.write.assert_not_called()
    assert notified(bot, logging.ERROR) == ["Failed setting chiller temperature."]


async def test_set_temperature_fps_is_on_fails(
    make_bot,
    chiller: Chiller,
    ieb: IEB,
    no_sleep: NoSleepAsyncio,
):
    # A failure reading the FPS power state must be logged, not raised.
    bot = make_bot(temperature="auto")

    ieb.fps_is_on.side_effect = RuntimeError("failed")  # type: ignore

    await bot._set_temperature(chiller)

    setpoint_device(chiller).write.assert_not_called()
    assert notified(bot, logging.ERROR) == ["Failed setting chiller temperature."]


@pytest.mark.parametrize("flow", [False, None])
async def test_set_flow_disabled(make_bot, chiller: Chiller, flow):
    bot = make_bot(flow=flow)
    bot.flow = flow

    await bot._set_flow(chiller)

    flow_device(chiller).read.assert_not_called()


@pytest.mark.parametrize("flow", [True, "auto"])
async def test_set_flow_from_config(
    make_bot,
    chiller: Chiller,
    monkeypatch: pytest.MonkeyPatch,
    flow,
):
    bot = make_bot(flow=6)
    bot.flow = flow

    await bot._set_flow(chiller)

    assert bot.flow == 6
    flow_device(chiller).write.assert_awaited_once_with(60)


@pytest.mark.parametrize("current, write", [(5.0, False), (5.05, False), (3.0, True)])
async def test_set_flow(make_bot, chiller: Chiller, current, write):
    bot = make_bot(flow=5.0)
    flow_device(chiller).read.return_value = (current, "gpm")

    await bot._set_flow(chiller)

    if write:
        flow_device(chiller).write.assert_awaited_once_with(50)
    else:
        flow_device(chiller).write.assert_not_called()


async def test_set_flow_invalid(make_bot, chiller: Chiller):
    bot = make_bot(flow="bad_value")

    await bot._set_flow(chiller)

    flow_device(chiller).write.assert_not_called()
    assert notified(bot, logging.WARNING) == ["Invalid chiller set point 'bad_value'."]


async def test_set_flow_fails(make_bot, chiller: Chiller, no_sleep: NoSleepAsyncio):
    bot = make_bot(flow=5.0)

    flow_device(chiller).read.side_effect = DriftError("failed")

    await bot._set_flow(chiller)

    assert flow_device(chiller).read.await_count == 10
    assert no_sleep.delays == [2] * 10
    assert notified(bot, logging.ERROR) == ["Failed setting chiller flow."]


async def test_loop(
    make_bot,
    chiller: Chiller,
    no_sleep: NoSleepAsyncio,
    monkeypatch: pytest.MonkeyPatch,
):
    bot = make_bot(temperature=10.0, flow=5.0)

    monkeypatch.setattr(Chiller, "create", classmethod(lambda cls: chiller))

    set_temperature = AsyncMock()
    set_flow = AsyncMock()
    monkeypatch.setattr(bot, "_set_temperature", set_temperature)
    monkeypatch.setattr(bot, "_set_flow", set_flow)

    await bot.start()

    while len(no_sleep.delays) < 2:
        await asyncio.sleep(0)

    await bot.stop()

    assert no_sleep.delays[:2] == [60, 60]
    assert set_temperature.await_count >= 2
    set_temperature.assert_awaited_with(chiller)
    set_flow.assert_awaited_with(chiller)
