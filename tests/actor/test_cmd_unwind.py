#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_cmd_unwind.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio

import numpy
import pytest

from jaeger.exceptions import JaegerError, TrajectoryError


pytestmark = [pytest.mark.usefixtures("vpositioners"), pytest.mark.asyncio]


async def invoke(actor, command_str: str, timeout: float = 20):
    """Invokes a command and waits for it to finish, with a timeout."""

    return await asyncio.wait_for(actor.invoke_mock_command(command_str), timeout)


def get_errors(actor) -> list[str]:
    """Returns the error keywords output by the actor."""

    return [reply["error"] for reply in actor.mock_replies if "error" in reply]


def get_trajectory(pids, start=(0.0, 0.0), end=(10.0, 170.0)):
    """Returns a simple trajectory from ``start`` to ``end``."""

    return {
        pid: {
            "alpha": [(start[0], 0.1), (end[0], 0.5)],
            "beta": [(start[1], 0.1), (end[1], 0.5)],
        }
        for pid in pids
    }


async def wait_for_call(mock, timeout: float = 1.0):
    """Waits until a mock has been called, or until the timeout."""

    elapsed = 0.0
    while not mock.called and elapsed < timeout:
        await asyncio.sleep(0.01)
        elapsed += 0.01


@pytest.fixture(autouse=True)
def mock_snapshot(vfps, mocker):
    """Prevents saving snapshots after the trajectories."""

    mocker.patch.object(vfps, "save_snapshot", return_value="snapshot.pdf")


@pytest.fixture()
async def folded(vfps, vpositioners):
    """Moves the virtual positioners to the folded position."""

    for vpositioner in vpositioners.values():
        vpositioner.position = (10.0, 170.0)

    await vfps.update_position()


@pytest.fixture()
def mock_unwind(mocker):
    """Mocks the kaiju unwind function (the grid includes non-virtual robots)."""

    return mocker.patch(
        "jaeger.actor.commands.unwind.unwind",
        return_value=get_trajectory([1, 2, 3, 4, 5]),
    )


@pytest.fixture()
def mock_explode(mocker):
    """Mocks the kaiju explode function."""

    return mocker.patch(
        "jaeger.actor.commands.unwind.explode",
        return_value=get_trajectory([1], start=(10.0, 170.0), end=(15.0, 165.0)),
    )


# unwind


async def test_unwind(actor, vpositioners, mock_unwind):
    actor.fps[5].disabled = True
    mock_unwind.return_value = get_trajectory([1, 2, 3, 4])

    command = await invoke(actor, "unwind --collision-buffer 2.5")
    assert command.status.did_succeed

    assert any(reply.get("folded") == "F" for reply in actor.mock_replies)

    mock_unwind.assert_awaited_once()
    assert mock_unwind.call_args.kwargs["collision_buffer"] == 2.5
    assert mock_unwind.call_args.kwargs["disabled"] == [5]
    assert mock_unwind.call_args.kwargs["force"] is False

    for pid in [1, 2, 3, 4]:
        assert vpositioners[pid].position == pytest.approx((10, 170), abs=0.01)


async def test_unwind_force(actor, mock_unwind):
    command = await invoke(actor, "unwind --force")
    assert command.status.did_succeed

    assert mock_unwind.call_args.kwargs["force"] is True


async def test_unwind_folded(actor, folded, mock_unwind):
    command = await invoke(actor, "unwind")
    assert command.status.did_succeed

    assert any(reply.get("folded") == "T" for reply in actor.mock_replies)
    mock_unwind.assert_not_called()


async def test_unwind_status(actor, mock_unwind):
    command = await invoke(actor, "unwind --status")
    assert command.status.did_succeed

    assert any(reply.get("folded") == "F" for reply in actor.mock_replies)
    mock_unwind.assert_not_called()


async def test_unwind_no_positioners(actor, mocker, mock_unwind):
    mocker.patch.object(actor.fps, "get_positions", return_value=numpy.array([]))

    command = await invoke(actor, "unwind")
    assert command.status.did_fail

    mock_unwind.assert_not_called()


@pytest.mark.parametrize("error", [ValueError, TrajectoryError])
async def test_unwind_calculation_fails(actor, mocker, error):
    mocker.patch(
        "jaeger.actor.commands.unwind.unwind",
        side_effect=error("deadlocks"),
    )

    command = await invoke(actor, "unwind")
    assert command.status.did_fail

    assert "Failed calculating trajectory" in get_errors(actor)[0]


async def test_unwind_trajectory_fails(actor, mocker, mock_unwind):
    mocker.patch.object(
        actor.fps,
        "send_trajectory",
        side_effect=TrajectoryError("collision"),
    )

    command = await invoke(actor, "unwind")
    assert command.status.did_fail

    assert "Trajectory failed with error: collision" in get_errors(actor)[0]


@pytest.mark.xfail(
    reason="unwind.py unwind_command(): 'command.fail()' is not returned when "
    "the FPS is locked, so the command coroutine keeps running after failing "
    "and calculates and sends the unwind trajectory.",
    strict=True,
)
async def test_unwind_locked(actor, mocker, mock_unwind):
    actor.fps._locked = True
    send_trajectory = mocker.patch.object(actor.fps, "send_trajectory")

    command = await invoke(actor, "unwind")
    assert command.status.did_fail

    assert "locked" in get_errors(actor)[0]

    # The command coroutine may still be running after the command has failed.
    await wait_for_call(send_trajectory)
    send_trajectory.assert_not_called()


# explode


@pytest.mark.parametrize("one", [None, 1])
async def test_explode(actor, vpositioners, folded, mock_explode, one):
    command_str = "explode 5" if one is None else f"explode --one {one} 5"
    command = await invoke(actor, command_str)
    assert command.status.did_succeed

    mock_explode.assert_awaited_once()
    assert mock_explode.call_args.kwargs["explode_deg"] == 5.0
    assert mock_explode.call_args.kwargs["positioner_id"] == one

    assert vpositioners[1].position == pytest.approx((15, 165), abs=0.01)


@pytest.mark.parametrize("error", [JaegerError, ValueError, TrajectoryError])
async def test_explode_calculation_fails(actor, mocker, error):
    mocker.patch(
        "jaeger.actor.commands.unwind.explode",
        side_effect=error("bad explode"),
    )

    command = await invoke(actor, "explode 5")
    assert command.status.did_fail

    assert "Failed calculating trajectory" in get_errors(actor)[0]


async def test_explode_trajectory_fails(actor, mocker, mock_explode):
    mocker.patch.object(
        actor.fps,
        "send_trajectory",
        side_effect=TrajectoryError("collision"),
    )

    command = await invoke(actor, "explode 5")
    assert command.status.did_fail

    assert "Trajectory failed with error: collision" in get_errors(actor)[0]


@pytest.mark.xfail(
    reason="unwind.py explode_command(): 'command.fail()' is not returned when "
    "the FPS is locked, so the command coroutine keeps running after failing "
    "and calculates and sends the explode trajectory.",
    strict=True,
)
async def test_explode_locked(actor, mocker, mock_explode):
    actor.fps._locked = True
    send_trajectory = mocker.patch.object(actor.fps, "send_trajectory")

    command = await invoke(actor, "explode 5")
    assert command.status.did_fail

    assert "locked" in get_errors(actor)[0]

    # The command coroutine may still be running after the command has failed.
    await wait_for_call(send_trajectory)
    send_trajectory.assert_not_called()
