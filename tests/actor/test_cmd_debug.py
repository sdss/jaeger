#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_cmd_debug.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio

import pytest

from jaeger import __version__, config


pytestmark = [pytest.mark.usefixtures("vpositioners"), pytest.mark.asyncio]


@pytest.mark.xfail(
    reason="debug.py: the 'debug' group (invoke_without_command=True) returns "
    "without finishing the command, so 'jaeger debug' never completes.",
    strict=True,
)
async def test_debug_no_subcommand(actor):
    command = actor.invoke_mock_command("debug")

    try:
        await asyncio.wait_for(asyncio.shield(command), timeout=1)
    except TimeoutError:
        command.set_status("f")  # Finish the command to avoid a dangling future.
        raise

    assert command.status.did_succeed


@pytest.mark.parametrize("config_file", [None, "/path/to/jaeger.yml"])
async def test_debug_info(actor, mocker, config_file):
    mocker.patch.object(config, "_CONFIG_FILE", config_file)

    command = await actor.invoke_mock_command("debug info")
    assert command.status.did_succeed

    versions = [reply["version"] for reply in actor.mock_replies if "version" in reply]
    config_files = [r["config_file"] for r in actor.mock_replies if "config_file" in r]

    assert __version__ in versions
    assert config_files == [config_file or "internal"]
