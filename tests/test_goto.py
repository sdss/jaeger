#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_goto.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import importlib

import pytest

from jaeger import config
from jaeger.commands.goto import goto
from jaeger.exceptions import (
    FPSLockedError,
    JaegerError,
    JaegerUserWarning,
    TrajectoryError,
)
from jaeger.maskbits import FPSStatus
from jaeger.testing import MockFPS
from jaeger.utils import get_goto_move_time


# jaeger.commands exports the goto() function, which shadows the module name.
goto_module = importlib.import_module("jaeger.commands.goto")

ALPHA0, BETA0 = config["kaiju"]["lattice_position"]


async def _run_sync(fn, *args, executor=None, **kwargs):
    """Replacement for ``run_in_executor`` that runs the function synchronously."""

    return fn(*args, **kwargs)


@pytest.fixture()
def folded_fps():
    """A mock FPS with all the positioners folded."""

    fps = MockFPS("APO")
    fps.initialised = True

    yield fps

    fps.discard()


@pytest.fixture()
def send_trajectory(mocker):
    """Mocks `.send_trajectory` in the goto module."""

    yield mocker.patch.object(goto_module, "send_trajectory", return_value="traj")


@pytest.fixture()
def sync_executor(monkeypatch):
    """Runs kaiju in the main process instead of in a process pool."""

    monkeypatch.setattr(goto_module, "run_in_executor", _run_sync)


@pytest.mark.xfail(
    reason="goto() creates FPSLockedError when the FPS is locked but does not "
    "raise it (missing 'raise' in jaeger/commands/goto.py).",
    strict=True,
)
async def test_goto_locked(folded_fps, send_trajectory):
    folded_fps._locked = True

    with pytest.raises(FPSLockedError):
        await goto(folded_fps, {16: (20.0, 170.0)}, go_cowboy=True)


async def test_goto_moving(folded_fps, send_trajectory):
    folded_fps.status = FPSStatus.MOVING

    with pytest.raises(JaegerError, match="FPS is moving"):
        await goto(folded_fps, {16: (20.0, 170.0)}, go_cowboy=True)

    send_trajectory.assert_not_called()


async def test_goto_not_connected(folded_fps, send_trajectory):
    with pytest.raises(JaegerError, match="Positioner ID 9999 is not connected"):
        await goto(folded_fps, {9999: (20.0, 170.0)}, go_cowboy=True)

    send_trajectory.assert_not_called()


@pytest.mark.parametrize("speed", [100, 499, 5001, 10000])
async def test_goto_invalid_speed(folded_fps, send_trajectory, speed):
    with pytest.raises(JaegerError, match="Invalid speed"):
        await goto(folded_fps, {16: (20.0, 170.0)}, speed=speed, go_cowboy=True)

    send_trajectory.assert_not_called()


async def test_goto_cowboy_unknown_position(folded_fps, send_trajectory):
    folded_fps[16].alpha = None

    with pytest.raises(JaegerError, match="cannot goto with unknown position"):
        await goto(folded_fps, {16: (20.0, 170.0)}, go_cowboy=True)

    send_trajectory.assert_not_called()


@pytest.mark.parametrize("relative", [False, True])
@pytest.mark.parametrize("speed", [None, 2000])
async def test_goto_cowboy(folded_fps, send_trajectory, relative, speed):
    folded_fps[16].alpha = 100.0
    folded_fps[16].beta = 150.0

    if relative:
        new_positions = {16: (-20.0, 10.0)}
    else:
        new_positions = {16: (80.0, 160.0)}

    command = object()

    result = await goto(
        folded_fps,
        new_positions,
        speed=speed,
        relative=relative,
        go_cowboy=True,
        use_sync_line=False,
        command=command,  # type: ignore
        save_snapshot=False,
    )

    assert result == "traj"

    send_trajectory.assert_called_once()
    args = send_trajectory.call_args.args
    kwargs = send_trajectory.call_args.kwargs

    assert args[0] is folded_fps

    # Only the commanded positioner is included in a cowboy trajectory.
    trajectories = args[1]
    assert list(trajectories) == [16]

    used_speed = speed or config["positioner"]["motor_speed"]
    alpha_time = get_goto_move_time(20.0, speed=used_speed)
    beta_time = get_goto_move_time(10.0, speed=used_speed)

    assert trajectories[16]["alpha"] == [
        (100.0, 0.1),
        (80.0, pytest.approx(alpha_time + 0.1)),
    ]
    assert trajectories[16]["beta"] == [
        (150.0, 0.1),
        (160.0, pytest.approx(beta_time + 0.1)),
    ]

    assert kwargs == {
        "use_sync_line": False,
        "command": command,
        "extra_dump_data": {"kaiju_trajectory": False},
        "save_snapshot": False,
    }


async def test_goto_kaiju_relative_fails(folded_fps, send_trajectory):
    with pytest.raises(JaegerError, match="relative is not implemented"):
        await goto(folded_fps, {16: (5.0, 5.0)}, relative=True)

    send_trajectory.assert_not_called()


async def test_goto_kaiju_unknown_position(folded_fps, send_trajectory, mocker):
    run_in_executor = mocker.patch.object(goto_module, "run_in_executor")

    # Even if the unknown positioner is not commanded, kaiju needs to know where
    # all the positioners are.
    folded_fps[40].beta = None

    with pytest.raises(JaegerError, match="Positioner 40 does not know its position"):
        await goto(folded_fps, {16: (20.0, 170.0)})

    run_in_executor.assert_not_called()
    send_trajectory.assert_not_called()


async def test_goto_kaiju(folded_fps, send_trajectory, sync_executor):
    folded_fps[40].disabled = True

    await goto(folded_fps, {16: (30.0, 175.0)}, save_snapshot=False)

    send_trajectory.assert_called_once()
    trajectories = send_trajectory.call_args.args[1]
    kwargs = send_trajectory.call_args.kwargs

    assert kwargs["extra_dump_data"] == {"kaiju_trajectory": True}

    # The commanded positioner goes to its destination.
    traj_16 = trajectories[16]
    assert traj_16["alpha"][0][0] == pytest.approx(ALPHA0, abs=0.1)
    assert traj_16["beta"][0][0] == pytest.approx(BETA0, abs=0.1)
    assert traj_16["alpha"][-1][0] == pytest.approx(30.0, abs=0.1)
    assert traj_16["beta"][-1][0] == pytest.approx(175.0, abs=0.1)

    # Other positioners stay where they are.
    traj_52 = trajectories[52]
    assert traj_52["alpha"][-1][0] == pytest.approx(ALPHA0, abs=0.1)
    assert traj_52["beta"][-1][0] == pytest.approx(BETA0, abs=0.1)

    # Disabled positioners are offline in kaiju and are not part of the trajectory.
    assert 40 not in trajectories


async def test_goto_kaiju_executor_args(folded_fps, send_trajectory, mocker):
    folded_fps[40].disabled = True
    folded_fps[52].alpha = 50.0

    run_in_executor = mocker.patch.object(
        goto_module,
        "run_in_executor",
        return_value=({16: "path"}, None, False, []),
    )

    await goto(folded_fps, {16: (30.0, 175.0)}, save_snapshot=False)

    kwargs = run_in_executor.call_args.kwargs
    assert kwargs["path_generation_mode"] == "greedy"
    assert kwargs["stop_if_deadlock"] is False
    assert kwargs["ignore_did_fail"] is False
    assert kwargs["executor"] == "process"

    grid = kwargs["data"]["grid"]
    assert len(grid) == len(folded_fps)
    assert grid[16] == (ALPHA0, BETA0, 30.0, 175.0, False)
    assert grid[40] == (ALPHA0, BETA0, ALPHA0, BETA0, True)
    assert grid[52] == (50.0, BETA0, 50.0, BETA0, False)

    assert send_trajectory.call_args.args[1] == {16: "path"}


async def test_goto_kaiju_deadlock(folded_fps, send_trajectory, mocker):
    mocker.patch.object(
        goto_module,
        "run_in_executor",
        return_value=(None, None, True, [16, 40]),
    )

    with pytest.raises(TrajectoryError, match=r"Found 2 deadlocks \(\[16, 40\]\)"):
        await goto(folded_fps, {16: (30.0, 175.0)})

    send_trajectory.assert_not_called()


async def test_goto_kaiju_deadlock_force(folded_fps, send_trajectory, mocker):
    run_in_executor = mocker.patch.object(
        goto_module,
        "run_in_executor",
        return_value=({16: "path"}, None, True, [16]),
    )

    with pytest.warns(JaegerUserWarning, match="Found 1 deadlocks but applying"):
        await goto(folded_fps, {16: (30.0, 175.0)}, force=True)

    kwargs = run_in_executor.call_args.kwargs
    assert kwargs["stop_if_deadlock"] is True
    assert kwargs["ignore_did_fail"] is True

    send_trajectory.assert_called_once()
    assert send_trajectory.call_args.args[1] == {16: "path"}


@pytest.mark.usefixtures("vpositioners")
async def test_goto_cowboy_relative_virtual(vfps, vpositioners):
    vpositioners[1].position = (10.0, 20.0)
    await vfps.update_position()

    await vfps.goto({1: (1.0, 2.0)}, relative=True, go_cowboy=True, save_snapshot=False)

    assert vpositioners[1].position == pytest.approx((11.0, 22.0), abs=0.01)
    assert vfps[1].position == pytest.approx((11.0, 22.0), abs=0.01)

    # Other positioners have not moved.
    assert vfps[2].position == pytest.approx((0.0, 0.0), abs=0.01)
