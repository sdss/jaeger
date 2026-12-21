#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_cmd_actor.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

# Tests for jaeger.actor.actor (the JaegerActor class itself).

from __future__ import annotations

import asyncio
import contextlib
import json
import os

import pytest

import clu

from jaeger import log
from jaeger.actor import JaegerActor
from jaeger.actor.actor import merge_json
from jaeger.exceptions import JaegerError


pytestmark = [pytest.mark.usefixtures("vpositioners"), pytest.mark.asyncio]


BASE_SCHEMA = os.path.realpath(
    os.path.join(os.path.dirname(__file__), "../../src/jaeger/etc/schema.json")
)


@pytest.fixture()
def custom_schema(tmp_path):
    """A custom schema with an extra property."""

    path = tmp_path / "custom_schema.json"
    path.write_text(
        json.dumps(
            {
                "type": "object",
                "properties": {"my_keyword": {"type": "string"}},
            }
        )
    )

    return str(path)


@pytest.fixture()
async def new_actor(vfps):
    """Returns a function to create new actors, and cleans them up."""

    actors: list[JaegerActor] = []

    def _new_actor(**kwargs):
        default_kwargs = {
            "name": "test_new_actor",
            "host": "localhost",
            "port": 19995,
            "log_dir": False,
            "config": {"chiller": {"config": None}},
            "observatory": "APO",
        }
        default_kwargs.update(kwargs)

        actor = JaegerActor(vfps, **default_kwargs)
        actors.append(actor)

        return actor

    yield _new_actor

    for actor in actors:
        log.removeHandler(actor.actor_handler)
        if log.warnings_logger:
            log.warnings_logger.removeHandler(actor.actor_handler)

        for task in [actor._alive_task, actor._status_watcher_task]:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


# merge_json


def test_merge_json_no_custom():
    assert merge_json(BASE_SCHEMA, None) == BASE_SCHEMA


def test_merge_json_same_file():
    assert merge_json(BASE_SCHEMA, BASE_SCHEMA) == BASE_SCHEMA


def test_merge_json(custom_schema):
    merged = merge_json(BASE_SCHEMA, custom_schema)

    assert isinstance(merged, dict)
    assert "my_keyword" in merged["properties"]
    assert "power_sextant" in merged["properties"]


def test_merge_json_temporary_file(custom_schema):
    path = merge_json(BASE_SCHEMA, custom_schema, write_temporary_file=True)

    assert isinstance(path, str) and os.path.exists(path)

    with open(path) as fd:
        merged = json.load(fd)

    os.remove(path)

    assert "my_keyword" in merged["properties"]


# JaegerActor


async def test_actor_custom_schema(new_actor, custom_schema):
    actor = new_actor(schema=custom_schema)

    assert "my_keyword" in actor.model.schema["properties"]
    assert "power_sextant" in actor.model.schema["properties"]


async def test_actor_observatory_from_environment(new_actor, monkeypatch):
    monkeypatch.setenv("OBSERVATORY", "LCO")

    actor = new_actor(observatory=None)
    assert actor.observatory == "LCO"


async def test_actor_no_observatory(vfps, monkeypatch):
    monkeypatch.delenv("OBSERVATORY", raising=False)

    with pytest.raises(JaegerError, match="Observatory not passed"):
        JaegerActor(
            vfps,
            name="test_new_actor",
            host="localhost",
            port=19995,
            log_dir=False,
        )


async def test_actor_chiller_bot(new_actor, mocker):
    chiller_bot = mocker.patch("jaeger.actor.actor.ChillerBot")

    actor = new_actor(config={"chiller": {"config": "chiller.yaml"}})

    chiller_bot.assert_called_once()
    assert actor.chiller is chiller_bot.return_value


@pytest.mark.parametrize("with_chiller", [False, True])
@pytest.mark.parametrize("bots", [False, True])
async def test_actor_start_stop(new_actor, mocker, with_chiller, bots):
    start = mocker.patch.object(clu.LegacyActor, "start")
    stop = mocker.patch.object(clu.LegacyActor, "stop")

    actor = new_actor()

    alerts = mocker.patch.object(actor, "alerts")
    alerts.start = mocker.AsyncMock()
    alerts.stop = mocker.AsyncMock()

    chiller = mocker.MagicMock()
    chiller.start = mocker.AsyncMock()
    chiller.stop = mocker.AsyncMock()
    actor.chiller = chiller if with_chiller else None

    await actor.start(alerts=bots, chiller=bots)

    start.assert_awaited_once()

    if bots:
        alerts.set_actor.assert_called_once_with(actor)
        alerts.start.assert_awaited_once()
    else:
        alerts.start.assert_not_called()

    if bots and with_chiller:
        chiller.set_actor.assert_called_once_with(actor)
        chiller.start.assert_awaited_once()
    else:
        chiller.start.assert_not_called()

    await actor.stop()

    stop.assert_awaited_once()
    alerts.stop.assert_awaited_once()

    if with_chiller:
        chiller.stop.assert_awaited_once()
    else:
        chiller.stop.assert_not_called()


async def test_actor_start_status_server(new_actor, mocker):
    server = mocker.patch("clu.protocol.TCPStreamPeriodicServer")
    server.return_value.start = mocker.AsyncMock()

    actor = new_actor()
    await actor.start_status_server(19996, delay=2)

    server.assert_called_once()
    assert server.call_args.args == ("localhost", 19996)
    assert server.call_args.kwargs["sleep_time"] == 2

    server.return_value.start.assert_awaited_once()


async def test_actor_report_status_cb(new_actor, mocker):
    actor = new_actor()

    transport = mocker.MagicMock()
    status = await actor._report_status_cb(transport)

    assert isinstance(status, dict)

    transport.write.assert_called_once()
    data = transport.write.call_args.args[0]
    assert data.endswith(b"\n")
    assert json.loads(data) == json.loads(json.dumps(status))


async def test_actor_status_watcher(actor):
    from jaeger.maskbits import FPSStatus

    actor.mock_replies.clear()

    new_status = FPSStatus.IDLE | FPSStatus.TEMPERATURE_VERY_COLD
    assert new_status != actor.fps.status
    actor.fps.set_status(new_status)

    await asyncio.sleep(0.05)

    statuses = [r["fps_status"] for r in actor.mock_replies if "fps_status" in r]
    assert f"0x{new_status.value:x}" in statuses
