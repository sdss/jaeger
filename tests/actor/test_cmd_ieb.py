#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_cmd_ieb.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest


pytestmark = [pytest.mark.usefixtures("vpositioners"), pytest.mark.asyncio]


async def invoke(actor, command_str: str, timeout: float = 20):
    """Invokes a command and waits for it to finish, with a timeout."""

    return await asyncio.wait_for(actor.invoke_mock_command(command_str), timeout)


def get_errors(actor) -> list[str]:
    """Returns the error keywords output by the actor."""

    return [reply["error"] for reply in actor.mock_replies if "error" in reply]


def get_texts(actor, flag: str | None = None) -> list[str]:
    """Returns the text keywords output by the actor."""

    return [
        reply["text"].strip('"')
        for reply in actor.mock_replies
        if "text" in reply and (flag is None or reply.flag == flag)
    ]


@pytest.fixture(autouse=True)
def fast_ieb(fast_sleep):
    fast_sleep("jaeger.actor.commands.ieb")


@pytest.mark.parametrize("ieb", [None, False])
async def test_ieb_not_connected(actor, ieb):
    actor.fps.ieb = ieb

    command = await invoke(actor, "ieb status")
    assert command.status.did_fail

    assert "ieb not connected" in get_errors(actor)[0]


async def test_ieb_disabled(actor):
    actor.fps.ieb.disabled = True

    command = await invoke(actor, "ieb status")
    assert command.status.did_fail

    assert "ieb not connected" in get_errors(actor)[0]


async def test_ieb_enable(actor):
    actor.fps.ieb.disabled = True

    command = await invoke(actor, "ieb enable")
    assert command.status.did_succeed

    assert actor.fps.ieb.disabled is False


async def test_ieb_disable(actor):
    command = await invoke(actor, "ieb disable")
    assert command.status.did_succeed

    assert actor.fps.ieb.disabled is True


@pytest.mark.parametrize(
    "subcommand,error",
    [
        ("enable", "IEB object does not exist"),
        ("disable", "IEB object does not exist"),
        ("info", "IEB is not conencted"),
        ("fbi LED1 50", "IEB is not conencted"),
    ],
)
async def test_ieb_not_ieb_instance(actor, subcommand, error):
    actor.fps.ieb = SimpleNamespace(disabled=False)  # Not an IEB instance.

    command = await invoke(actor, f"ieb {subcommand}")
    assert command.status.did_fail

    assert error in get_errors(actor)[0]


async def test_ieb_status(actor):
    command = await invoke(actor, "ieb status")
    assert command.status.did_succeed

    reply = actor.mock_replies[-1]
    for category in actor.fps.ieb.get_categories():
        assert category in reply


@pytest.mark.xfail(
    reason="ieb.py status(): an unknown category is reported with a warning but "
    "_get_category_data() is still called for it, which raises KeyError when "
    "looking it up in the actor schema, so the command fails.",
    strict=True,
)
async def test_ieb_status_unknown_category(actor, mocker):
    mocker.patch.object(
        actor.fps.ieb,
        "get_categories",
        return_value={"power_sextant", "bad_category"},
    )

    command = await invoke(actor, "ieb status")
    assert command.status.did_succeed

    assert any("bad_category" in text for text in get_texts(actor, "w"))
    assert "power_sextant" in actor.mock_replies[-1]


async def test_ieb_fbi(actor):
    command = await invoke(actor, "ieb fbi LED1 LED2 50")
    assert command.status.did_succeed

    raw_value = 32 * int(1023 * 0.5)
    for device in ["LED1", "LED2"]:
        assert (await actor.fps.ieb.get_device(device).read(adapt=False)) == raw_value

    assert "fbi_led" in actor.mock_replies[-1]


async def test_ieb_fbi_no_devices(actor):
    command = await invoke(actor, "ieb fbi 50")
    assert command.status.did_fail

    assert "No devices provided" in get_errors(actor)[0]


async def test_ieb_fbi_unknown_device(actor):
    command = await invoke(actor, "ieb fbi BADLED 50")
    assert command.status.did_fail

    assert "Cannot find device 'BADLED'" in get_errors(actor)[0]


async def test_ieb_fbi_invalid_device(actor):
    command = await invoke(actor, "ieb fbi PS1 50")
    assert command.status.did_fail

    assert "Invalid device mode for 'PS1'" in get_errors(actor)[0]


async def test_ieb_fbi_invalid_value(actor):
    command = await invoke(actor, "ieb fbi LED1 150")
    assert command.status.did_fail


@pytest.mark.parametrize("verbose", [False, True])
async def test_ieb_info(actor, verbose):
    command = await invoke(actor, "ieb info" + (" -v" if verbose else ""))
    assert command.status.did_succeed

    texts = get_texts(actor)
    assert "Modules:" in texts
    assert "  DO1:" in texts
    assert "      PS1:" in texts
    assert "Keywords:" in texts
    assert any(text.startswith("  power_sextant=[PS1") for text in texts)

    assert any("relay type: NC" in text for text in texts) is verbose
    assert any("mode: coil" in text for text in texts) is verbose
