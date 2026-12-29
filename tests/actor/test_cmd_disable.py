#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_cmd_disable.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio

import pytest

from jaeger import config
from jaeger.disabled import DisabledState


pytestmark = [pytest.mark.usefixtures("vpositioners"), pytest.mark.asyncio]


async def invoke(actor, command_str: str, timeout: float = 10):
    """Invokes a command and waits for it to finish, with a timeout."""

    return await asyncio.wait_for(actor.invoke_mock_command(command_str), timeout)


@pytest.fixture()
def disabled_config(monkeypatch):
    """Sets permanently disabled and offline positioners in the configuration."""

    monkeypatch.setitem(config["fps"], "disabled_positioners", [4])
    monkeypatch.setitem(config["fps"], "offline_positioners", {5: [10.0, 170.0]})

    yield config


async def test_disable(actor):
    command = await invoke(actor, "disable 1 2")
    assert command.status.did_succeed

    assert actor.fps[1].disabled and actor.fps[2].disabled
    assert not actor.fps[3].disabled
    assert {1, 2} <= actor.fps.disabled

    reply = actor.mock_replies[-1]
    assert reply["permanently_disabled"] == ""
    assert reply["manually_disabled"] == "1,2"


async def test_disable_no_positioners(actor):
    actor.fps[3].disabled = True

    command = await invoke(actor, "disable")
    assert command.status.did_succeed

    assert actor.mock_replies[-1]["manually_disabled"] == "3"


async def test_disable_already_disabled(actor):
    actor.fps[1].disabled = True

    command = await invoke(actor, "disable 1")
    assert command.status.did_succeed

    warnings = [reply for reply in actor.mock_replies if reply.flag == "w"]
    assert any("already disabled" in reply.get("text", "") for reply in warnings)


async def test_disable_unknown_positioner(actor):
    command = await invoke(actor, "disable 1 100")
    assert command.status.did_fail

    assert "100 is not in the array" in actor.mock_replies[-1]["error"]


async def test_disable_permanently_disabled(actor, disabled_config):
    actor.fps[4].disabled = True
    actor.fps[5].offline = True
    actor.fps[2].offline = True

    command = await invoke(actor, "disable 1")
    assert command.status.did_succeed

    reply = actor.mock_replies[-1]
    assert reply["permanently_disabled"] == "4,5"
    assert reply["manually_disabled"] == "1,2"

    # The configuration has not been modified.
    assert config["fps"]["disabled_positioners"] == [4]


async def test_enable(actor):
    actor.fps[1].disabled = True
    actor.fps[2].offline = True

    command = await invoke(actor, "enable 1")
    assert command.status.did_succeed
    assert actor.fps[1].disabled is False

    command = await invoke(actor, "enable 2")
    assert command.status.did_succeed
    assert actor.fps[2].offline is False


async def test_enable_multiple(actor, disabled_state):
    # 16 is not connected.
    await invoke(actor, "disable 1 2 3 16")

    command = await invoke(actor, "enable 1 2 16")
    assert command.status.did_succeed

    assert not actor.fps[1].disabled and not actor.fps[2].disabled
    assert actor.fps[3].disabled
    assert 16 not in actor.fps.disabled
    assert set(saved(disabled_state)) == {3}


@pytest.mark.parametrize("bad_pid", [4, 100])
async def test_enable_multiple_fails(actor, disabled_state, disabled_config, bad_pid):
    await invoke(actor, "disable 1 2")

    command = await invoke(actor, f"enable 1 {bad_pid} 2")
    assert command.status.did_fail

    # None of the positioners have been enabled.
    assert actor.fps[1].disabled and actor.fps[2].disabled
    assert set(saved(disabled_state)) == {1, 2}


async def test_enable_no_positioners(actor):
    actor.fps[1].disabled = True

    command = await invoke(actor, "enable")
    assert command.status.did_fail
    assert actor.fps[1].disabled


async def test_enable_not_disabled(actor):
    command = await invoke(actor, "enable 1")
    assert command.status.did_succeed

    warnings = [reply for reply in actor.mock_replies if reply.flag == "w"]
    assert any("is not disabled" in reply.get("text", "") for reply in warnings)


async def test_enable_unknown_positioner(actor):
    command = await invoke(actor, "enable 100")
    assert command.status.did_fail

    assert "100 is not in the array" in actor.mock_replies[-1]["error"]


@pytest.mark.parametrize("pid", [4, 5])
async def test_enable_permanently_disabled(actor, disabled_config, pid):
    actor.fps[pid].disabled = True

    command = await invoke(actor, f"enable {pid}")
    assert command.status.did_fail

    assert "permanently disabled" in actor.mock_replies[-1]["error"]
    assert actor.fps[pid].disabled is True


async def test_enable_does_not_modify_config(actor, disabled_config):
    actor.fps[1].disabled = True

    command = await invoke(actor, "enable 1")
    assert command.status.did_succeed

    assert config["fps"]["disabled_positioners"] == [4]


@pytest.fixture()
async def powered_off(actor):
    """Simulates an array that is powered off, with no positioners connected."""

    vpositioners = actor.fps._vpositioners.copy()

    actor.fps._vpositioners.clear()
    await actor.fps.initialise()
    assert len(actor.fps.positioners) == 0

    yield actor.fps

    actor.fps._vpositioners.update(vpositioners)


async def test_disable_powered_off(actor, powered_off):
    command = await invoke(actor, "disable 16")
    assert command.status.did_succeed

    warnings = [reply for reply in actor.mock_replies if reply.flag == "w"]
    assert any("16 is not connected" in reply.get("text", "") for reply in warnings)
    assert actor.mock_replies[-1]["manually_disabled"] == "16"

    # Power on the array. The positioner must be disabled when it is found.
    actor.fps.add_virtual_positioner(16)
    actor.fps.add_virtual_positioner(37)
    await actor.fps.initialise()

    assert actor.fps[16].disabled is True
    assert actor.fps[37].disabled is False


async def test_disable_powered_off_already_disabled(actor, powered_off):
    await invoke(actor, "disable 16")
    command = await invoke(actor, "disable 16")
    assert command.status.did_succeed

    warnings = [reply for reply in actor.mock_replies if reply.flag == "w"]
    assert any("already disabled" in reply.get("text", "") for reply in warnings)
    assert actor.mock_replies[-1]["manually_disabled"] == "16"


async def test_disable_powered_off_unknown_positioner(actor, powered_off):
    command = await invoke(actor, "disable 100")
    assert command.status.did_fail

    assert "100 is not in the array" in actor.mock_replies[-1]["error"]
    assert 100 not in actor.fps.disabled


async def test_enable_powered_off(actor, powered_off):
    await invoke(actor, "disable 16")

    command = await invoke(actor, "enable 16")
    assert command.status.did_succeed
    assert 16 not in actor.fps.disabled

    actor.fps.add_virtual_positioner(16)
    await actor.fps.initialise()
    assert actor.fps[16].disabled is False


async def test_enable_powered_off_not_disabled(actor, powered_off):
    command = await invoke(actor, "enable 16")
    assert command.status.did_succeed

    warnings = [reply for reply in actor.mock_replies if reply.flag == "w"]
    assert any("is not disabled" in reply.get("text", "") for reply in warnings)


@pytest.fixture()
def disabled_state(actor, tmp_path):
    """Enables persisting the list of disabled positioners."""

    actor.fps.disabled_state = DisabledState(tmp_path / "disabled.json", "APO")

    yield actor.fps.disabled_state


def saved(state: DisabledState):
    """Returns the positioners saved to disk."""

    return DisabledState(state.path, state.observatory).positioners


async def test_disable_persists(actor, disabled_state):
    command = await invoke(actor, "disable 1 16 --reason 'Bad beta'")
    assert command.status.did_succeed

    assert set(saved(disabled_state)) == {1, 16}
    assert saved(disabled_state)[1]["reason"] == "Bad beta"

    # One connected and one not connected.
    for pid in [1, 16]:
        command = await invoke(actor, f"enable {pid}")
        assert command.status.did_succeed

    assert saved(disabled_state) == {}


async def test_disable_temporary(actor, disabled_state):
    command = await invoke(actor, "disable --temporary 1 16")
    assert command.status.did_succeed

    assert actor.fps[1].disabled
    assert {1, 16} <= actor.fps.disabled
    assert saved(disabled_state) == {}


async def test_disable_permanently_disabled_not_saved(
    actor, disabled_state, disabled_config
):
    command = await invoke(actor, "disable 1 4")
    assert command.status.did_succeed

    assert set(saved(disabled_state)) == {1}


async def test_disable_write_fails(actor, disabled_state, mocker):
    mocker.patch.object(disabled_state, "save", side_effect=OSError("disk full"))

    command = await invoke(actor, "disable 1")
    assert command.status.did_succeed
    assert actor.fps[1].disabled

    warnings = [reply for reply in actor.mock_replies if reply.flag == "w"]
    assert any("will not persist" in reply.get("text", "") for reply in warnings)


async def test_enable_restored_not_in_wok(actor, disabled_state):
    disabled_state.add(100)
    actor.fps.disabled.add(100)

    command = await invoke(actor, "enable 100")
    assert command.status.did_succeed

    assert 100 not in actor.fps.disabled
    assert saved(disabled_state) == {}
