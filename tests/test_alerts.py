#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_alerts.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
import importlib
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from typing import Any

import pytest

from drift import DriftError, Relay

from jaeger import config
from jaeger.alerts import AlertsBot
from jaeger.ieb import IEB, Chiller


class FakeReadings(dict):
    """Replaces ``Drift.read_device`` returning values from a dictionary.

    Mimics the real method: with ``adapt=True`` returns a tuple of value and
    units, otherwise only the raw value. Exceptions are raised.

    """

    async def __call__(self, name: str, adapt: bool = True):
        value = self[name]
        if isinstance(value, Exception):
            raise value
        return (value, None) if adapt else value


class FakeFliswarmModel:
    """A minimal replacement for the CLU fliswarm model."""

    def __init__(self):
        self._callbacks: list = []

    def register_callback(self, cb):
        self._callbacks.append(cb)

    def remove_callback(self, cb):
        self._callbacks.remove(cb)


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
async def ieb(ieb_config_file: str):
    yield IEB.create(ieb_config_file)


@pytest.fixture()
def readings(ieb: IEB, monkeypatch: pytest.MonkeyPatch):
    """Readings for the IEB devices. Defaults are all within limits."""

    values = FakeReadings(
        {
            config["alerts"]["robot"]["sensor"]: 20.0,
            config["alerts"]["ieb"]["sensor"]: 20.0,
            config["alerts"]["flow"]["sensor"]: 1.0,
            config["alerts"]["temperature"]["sensor_temp"]: 20.0,
            config["alerts"]["temperature"]["sensor_rh"]: 20.0,
            **{f"GFA{ii}": "closed" for ii in range(1, 7)},
        }
    )
    monkeypatch.setattr(ieb, "read_device", values)

    return values


@pytest.fixture()
def no_sleep(monkeypatch: pytest.MonkeyPatch):
    fake = NoSleepAsyncio()
    monkeypatch.setattr(alerts_module, "asyncio", fake)
    return fake


@pytest.fixture()
def actor():
    actor = MagicMock()
    actor.models = {}
    return actor


@pytest.fixture()
def bot(ieb: IEB, readings: FakeReadings, actor: MagicMock):
    alerts_bot = AlertsBot(SimpleNamespace(ieb=ieb))  # type: ignore
    alerts_bot.set_actor(actor)
    alerts_bot.notify = MagicMock(wraps=alerts_bot.notify)

    yield alerts_bot


@pytest.fixture()
def bot_no_ieb(actor: MagicMock):
    alerts_bot = AlertsBot(SimpleNamespace(ieb=None))  # type: ignore
    alerts_bot.set_actor(actor)
    alerts_bot.notify = MagicMock(wraps=alerts_bot.notify)

    yield alerts_bot


@pytest.fixture()
def relay_open(mocker):
    """Mocks `.Relay.open` to record which relays are opened."""

    return mocker.patch.object(Relay, "open", autospec=True)


def opened_relays(relay_open: MagicMock) -> list[str]:
    return [call.args[0].name.upper() for call in relay_open.call_args_list]


def notified(bot: AlertsBot, level: int | None = None) -> str:
    """Returns the text messages passed to ``bot.notify``, joined by new lines."""

    assert isinstance(bot.notify, MagicMock)

    messages = []
    for call in bot.notify.call_args_list:
        message = call.args[0]
        msg_level = call.kwargs.get(
            "level", call.args[1] if len(call.args) > 1 else None
        )
        if not isinstance(message, str):
            continue
        if level is None or msg_level == level:
            messages.append(message)

    return "\n".join(messages)


def keyword_outputs(actor: MagicMock, keyword: str) -> list[tuple[str, int]]:
    """Returns the ``(message_code, value)`` of each output of a keyword."""

    outputs = []
    for call in actor.write.call_args_list:
        message = call.kwargs["message"]
        if keyword in message:
            outputs.append((call.args[0], message[keyword]))

    return outputs


# jaeger.alerts is shadowed by the actor command group with the same name.
alerts_module = importlib.import_module("jaeger.alerts")


def gfa_status_key(camera: str, temperature: float, name: str = "status"):
    value: list[Any] = [camera] + [0] * 20
    value[17] = temperature
    return SimpleNamespace(name=name, value=value)


def test_reset(bot: AlertsBot):
    bot.keywords["alert_fps_flow"] = True
    bot._gfa_alerts["gfa1"] = True

    bot.reset()

    assert all(value is False for value in bot.keywords.values())
    assert bot._gfa_alerts == {}


def test_set_keyword(bot: AlertsBot, actor: MagicMock):
    assert bot.set_keyword("alert_fps_flow", True) is True
    assert bot.keywords["alert_fps_flow"] is True

    # The keyword is output again while the alert is active, but has not changed.
    assert bot.set_keyword("alert_fps_flow", True) is False

    # Clearing the alert is output once as info.
    assert bot.set_keyword("alert_fps_flow", False) is True
    assert bot.set_keyword("alert_fps_flow", False) is False

    assert keyword_outputs(actor, "alert_fps_flow") == [("w", 1), ("w", 1), ("i", 0)]


def test_set_keyword_invalid(bot: AlertsBot):
    with pytest.raises(KeyError):
        bot.set_keyword("alert_bad_keyword", True)


async def test_check_robots_ok(bot: AlertsBot, relay_open: MagicMock):
    bot.keywords["alert_robot_temp_warning"] = True
    bot.keywords["alert_robot_temp_critical"] = True

    await bot._check_robots()

    assert bot.keywords["alert_robot_temp_warning"] is False
    assert bot.keywords["alert_robot_temp_critical"] is False
    relay_open.assert_not_called()


async def test_check_robots_warning(
    bot: AlertsBot,
    readings: FakeReadings,
    relay_open: MagicMock,
):
    robot_config = config["alerts"]["robot"]
    readings[robot_config["sensor"]] = robot_config["warning"]

    await bot._check_robots()

    assert bot.keywords["alert_robot_temp_warning"] is True
    assert bot.keywords["alert_robot_temp_critical"] is False
    relay_open.assert_not_called()


async def test_check_robots_critical(
    bot: AlertsBot,
    readings: FakeReadings,
    relay_open: MagicMock,
):
    robot_config = config["alerts"]["robot"]
    readings[robot_config["sensor"]] = robot_config["critical"] + 1

    await bot._check_robots()

    assert bot.keywords["alert_robot_temp_critical"] is True
    assert opened_relays(relay_open) == [f"PS{ii}" for ii in range(1, 7)]

    # A second check with the alert already active does not shut down again.
    relay_open.reset_mock()
    await bot._check_robots()
    relay_open.assert_not_called()


async def test_check_ieb_ok(bot: AlertsBot, relay_open: MagicMock):
    bot.keywords["alert_ieb_temp_warning"] = True

    await bot._check_ieb()

    assert bot.keywords["alert_ieb_temp_warning"] is False
    assert bot.keywords["alert_ieb_temp_critical"] is False
    relay_open.assert_not_called()


async def test_check_ieb_warning(bot: AlertsBot, readings: FakeReadings):
    ieb_config = config["alerts"]["ieb"]
    readings[ieb_config["sensor"]] = ieb_config["warning"] + 0.5

    await bot._check_ieb()

    assert bot.keywords["alert_ieb_temp_warning"] is True
    assert bot.keywords["alert_ieb_temp_critical"] is False


async def test_check_ieb_critical(
    bot: AlertsBot,
    readings: FakeReadings,
    relay_open: MagicMock,
    no_sleep: NoSleepAsyncio,
):
    ieb_config = config["alerts"]["ieb"]
    readings[ieb_config["sensor"]] = ieb_config["critical"] + 1

    await bot._check_ieb()

    assert bot.keywords["alert_ieb_temp_critical"] is True

    # Shuts down everything: power supplies, GFAs, CAN modules, and NUCs.
    expected = [
        f"{dev}{ii}" for dev in ["PS", "GFA", "CM", "NUC"] for ii in range(1, 7)
    ]
    assert opened_relays(relay_open) == expected

    relay_open.reset_mock()
    await bot._check_ieb()
    relay_open.assert_not_called()


@pytest.mark.xfail(
    reason="AlertsBot._check_ieb compares the (value, units) tuple returned by "
    "IEB.read_device() to 'open' so GFA alerts are never cleared when the "
    "camera is powered off.",
    strict=True,
)
async def test_check_ieb_clears_gfa_alerts_if_off(
    bot: AlertsBot,
    readings: FakeReadings,
):
    bot._gfa_alerts = {"gfa1": True, "gfa2": True}
    readings["GFA1"] = "open"

    await bot._check_ieb()

    assert bot._gfa_alerts == {"gfa2": True}


@pytest.mark.parametrize(
    "key",
    [gfa_status_key("gfa1", 100.0, name="other_key"), gfa_status_key("fvc", 100.0)],
)
async def test_check_gfa_ignored(bot: AlertsBot, relay_open: MagicMock, key):
    await bot._check_gfa({}, key)

    assert bot._gfa_alerts == {}
    assert bot.keywords["alert_gfa_temp_critical"] is False
    relay_open.assert_not_called()


async def test_check_gfa_warning(bot: AlertsBot, relay_open: MagicMock):
    temperature = config["alerts"]["gfa"]["warning"]

    await bot._check_gfa({}, gfa_status_key("gfa1", temperature))  # type: ignore

    assert bot.keywords["alert_gfa_temp_warning"] is True
    assert bot.keywords["alert_gfa_temp_critical"] is False
    assert bot._gfa_alerts == {"gfa1": True}
    relay_open.assert_not_called()


async def test_check_gfa_critical(
    bot: AlertsBot,
    relay_open: MagicMock,
    no_sleep: NoSleepAsyncio,
):
    temperature = config["alerts"]["gfa"]["critical"]

    await bot._check_gfa({}, gfa_status_key("gfa3", temperature))  # type: ignore

    assert bot.keywords["alert_gfa_temp_critical"] is True
    assert bot._gfa_alerts == {"gfa3": True}
    assert opened_relays(relay_open) == [f"GFA{ii}" for ii in range(1, 7)]

    # Only shuts down the cameras once.
    relay_open.reset_mock()
    await bot._check_gfa({}, gfa_status_key("gfa3", temperature))  # type: ignore
    relay_open.assert_not_called()


async def test_check_gfa_clear(bot: AlertsBot):
    warning = config["alerts"]["gfa"]["warning"]

    await bot._check_gfa({}, gfa_status_key("gfa1", warning))  # type: ignore
    await bot._check_gfa({}, gfa_status_key("gfa2", warning))  # type: ignore
    assert bot.keywords["alert_gfa_temp_warning"] is True

    # The alert is not cleared until all the cameras are below the limits.
    await bot._check_gfa({}, gfa_status_key("gfa1", 0.0))  # type: ignore
    assert bot.keywords["alert_gfa_temp_warning"] is True

    await bot._check_gfa({}, gfa_status_key("gfa2", 0.0))  # type: ignore
    assert bot.keywords["alert_gfa_temp_warning"] is False
    assert bot.keywords["alert_gfa_temp_critical"] is False
    assert bot._gfa_alerts == {"gfa1": False, "gfa2": False}


@pytest.mark.parametrize("delta, alert", [(-0.01, True), (0.0, False), (1.0, False)])
async def test_check_flow(
    bot: AlertsBot,
    readings: FakeReadings,
    delta: float,
    alert: bool,
):
    flow_config = config["alerts"]["flow"]
    readings[flow_config["sensor"]] = flow_config["critical"] + delta

    await bot._check_flow()

    assert bot.keywords["alert_fps_flow"] is alert


async def test_get_dew_point_temperature(bot: AlertsBot, readings: FakeReadings):
    temp_config = config["alerts"]["temperature"]
    readings[temp_config["sensor_temp"]] = 10.0
    readings[temp_config["sensor_rh"]] = 80.0

    assert await bot.get_dew_point_temperarure() == (10.0, 6.0)


@pytest.mark.parametrize("rh, alert", [(20.0, False), (90.0, True)])
async def test_check_outside_temperature(
    bot: AlertsBot,
    readings: FakeReadings,
    rh: float,
    alert: bool,
):
    readings[config["alerts"]["temperature"]["sensor_rh"]] = rh

    await bot._check_outside_temperature()

    assert bot.keywords["alert_dew_point"] is alert


@pytest.fixture()
async def chiller(monkeypatch: pytest.MonkeyPatch, readings: FakeReadings):
    """A chiller with an ``alert_`` device and mocked readings."""

    chiller = Chiller.from_config(
        {
            "address": "127.0.0.1",
            "modules": {
                "chiller": {
                    "mode": "holding_register",
                    "devices": {
                        "DISPLAY_VALUE": {"address": 1},
                        "ALERT_LOW_FLOW": {"address": 2},
                        "ALERT_HIGH_TEMP": {"address": 3},
                    },
                }
            },
        }
    )

    chiller_readings = FakeReadings(
        {"DISPLAY_VALUE": 20.0, "alert_low_flow": 0, "alert_high_temp": 0}
    )
    monkeypatch.setattr(chiller, "read_device", chiller_readings)
    monkeypatch.setattr(Chiller, "create", classmethod(lambda cls: chiller))

    yield chiller_readings


@pytest.mark.parametrize("fluid_temp, alert", [(20.0, False), (5.0, True)])
async def test_check_chiller_dew_point(
    bot: AlertsBot,
    chiller: FakeReadings,
    fluid_temp: float,
    alert: bool,
):
    # Dew point is 20 - (100 - 20) / 5 = 4 degC.
    chiller["DISPLAY_VALUE"] = fluid_temp

    await bot._check_chiller()

    assert bot.keywords["alert_chiller_dew_point"] is alert
    assert bot.keywords["alert_chiller_fault"] is False


async def test_check_chiller_fault(bot: AlertsBot, chiller: FakeReadings):
    chiller["alert_high_temp"] = 1

    await bot._check_chiller()

    assert bot.keywords["alert_chiller_fault"] is True

    chiller["alert_high_temp"] = 0

    await bot._check_chiller()

    assert bot.keywords["alert_chiller_fault"] is False


@pytest.mark.xfail(
    reason="AlertsBot._check_chiller looks for devices starting with 'alert_' "
    "but the chiller configuration files name the alarm devices 'ALARM_*', "
    "so alert_chiller_fault never triggers.",
    strict=True,
)
async def test_check_chiller_fault_site_config(
    bot: AlertsBot,
    monkeypatch: pytest.MonkeyPatch,
):
    chiller = Chiller.create()
    assert chiller is not None

    async def read_device(name: str, adapt: bool = True):
        if name.lower().startswith("alarm_comp_fault"):
            return 1
        return (20.0, None) if adapt else 0

    monkeypatch.setattr(chiller, "read_device", read_device)
    monkeypatch.setattr(Chiller, "create", classmethod(lambda cls: chiller))

    await bot._check_chiller()

    assert bot.keywords["alert_chiller_fault"] is True


@pytest.mark.xfail(
    reason="AlertsBot._check_chiller continues after failing to read the "
    "chiller and raises UnboundLocalError because fluid_temp is not defined.",
    strict=True,
)
async def test_check_chiller_read_fails(bot: AlertsBot, chiller: FakeReadings):
    chiller["DISPLAY_VALUE"] = DriftError("Failed reading device.")

    await bot._check_chiller()


@pytest.mark.parametrize(
    "check",
    [
        "_check_robots",
        "_check_ieb",
        "_check_flow",
        "_check_outside_temperature",
        "_check_chiller",
    ],
)
async def test_checks_no_ieb(bot_no_ieb: AlertsBot, check: str):
    await getattr(bot_no_ieb, check)()

    assert "IEB not connected" in notified(bot_no_ieb)
    assert all(value is False for value in bot_no_ieb.keywords.values())


async def test_shutdown_no_ieb(bot_no_ieb: AlertsBot, relay_open: MagicMock):
    await bot_no_ieb.shutdown_fps(nucs=True, gfas=True, cans=True)
    await bot_no_ieb.shutdown_gfas()
    await bot_no_ieb._shutdown_device("PS1")

    errors = notified(bot_no_ieb, logging.ERROR)
    assert "cannot power off FPS" in errors
    assert "cannot power off GFAs" in errors
    assert "cannot find device PS1" in errors
    relay_open.assert_not_called()


async def test_shutdown_fps(bot: AlertsBot, relay_open: MagicMock):
    await bot.shutdown_fps()

    assert opened_relays(relay_open) == [f"PS{ii}" for ii in range(1, 7)]


async def test_shutdown_device_instance(bot: AlertsBot, relay_open: MagicMock):
    assert isinstance(bot.ieb, IEB)

    await bot._shutdown_device(bot.ieb.get_device("NUC2"))

    assert opened_relays(relay_open) == ["NUC2"]


async def test_start_stop(
    bot: AlertsBot,
    actor: MagicMock,
    no_sleep: NoSleepAsyncio,
    monkeypatch: pytest.MonkeyPatch,
):
    actor.models["fliswarm"] = FakeFliswarmModel()

    checks = {}
    for name in [
        "_check_robots",
        "_check_ieb",
        "_check_flow",
        "_check_outside_temperature",
        "_check_chiller",
    ]:
        checks[name] = AsyncMock()
        monkeypatch.setattr(bot, name, checks[name])

    await bot.start(delay=0.1)

    assert no_sleep.delays[0] == 0.1
    assert actor.models["fliswarm"]._callbacks == [bot._check_gfa]

    while len(no_sleep.delays) < 3:
        await asyncio.sleep(0)

    await bot.stop()

    assert bot._task is not None and bot._task.done()
    assert actor.models["fliswarm"]._callbacks == []

    for check in checks.values():
        assert check.await_count >= 2

    assert no_sleep.delays[1:] == [bot.interval] * (len(no_sleep.delays) - 1)


async def test_loop_coroutine_fails(
    bot: AlertsBot,
    no_sleep: NoSleepAsyncio,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setitem(config["alerts"], "enabled", ["flow"])
    check_flow = AsyncMock(side_effect=ValueError("bad flow"))
    check_flow.__name__ = "_check_flow"
    monkeypatch.setattr(bot, "_check_flow", check_flow)

    await bot.start()
    while len(no_sleep.delays) < 2:
        await asyncio.sleep(0)
    await bot.stop()

    # The loop continues after the failure.
    assert bot._check_flow.await_count >= 2  # type: ignore
    assert "Failed running alerts coroutine _check_flow: bad flow" in notified(bot)


async def test_start_no_fliswarm(bot: AlertsBot, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setitem(config["alerts"], "enabled", ["gfa"])

    await bot.start()
    await bot.stop()

    assert "Failed starting GFA alert monitoring." in notified(bot, logging.ERROR)
