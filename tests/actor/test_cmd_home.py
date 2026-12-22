#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_cmd_home.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio

from typing import ClassVar

import pytest

from jaeger.actor.commands.home import check_positions
from jaeger.exceptions import FPSLockedError, TrajectoryError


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
        reply["text"]
        for reply in actor.mock_replies
        if "text" in reply and (flag is None or reply.flag == flag)
    ]


class FakeRobot:
    """A minimal replacement for a kaiju robot."""

    def __init__(self, robot_id: int):
        self.id = robot_id
        self.isOffline = False
        self.betaOffDeg = 1.0
        self.alpha = 10.0
        self.beta = 170.0
        self.destination = (10.0, 170.0)

    def setAlphaBeta(self, alpha: float, beta: float):
        self.alpha = alpha
        self.beta = beta

    def setDestinationAlphaBeta(self, alpha: float, beta: float):
        self.destination = (alpha, beta)


class FakeRobotGrid:
    """A minimal replacement for a kaiju robot grid with robots 1-5."""

    collided: ClassVar[set[int]] = set()

    def __init__(self, fps):
        self.robotDict = {pid: FakeRobot(pid) for pid in fps.positioners}
        for pid, robot in self.robotDict.items():
            robot.isOffline = fps[pid].disabled

    def isCollided(self, robot_id: int):
        return robot_id in self.collided


@pytest.fixture()
async def folded(vfps, vpositioners):
    """Moves the virtual positioners to the folded position."""

    for vpositioner in vpositioners.values():
        vpositioner.position = (10.0, 170.0)

    await vfps.update_position()


@pytest.fixture()
def mock_home(vfps, mocker):
    """Mocks the home method of the positioners."""

    return {pid: mocker.patch.object(vfps[pid], "home") for pid in vfps.positioners}


@pytest.fixture()
def mock_goto(vfps, mocker):
    """Mocks FPS.goto (kaiju goto cannot be used with the virtual robots)."""

    return mocker.patch.object(vfps, "goto")


@pytest.fixture()
def mock_kaiju(vfps, mocker):
    """Mocks the kaiju grid, path generation, and trajectories."""

    grids: list[FakeRobotGrid] = []

    def get_robot_grid(fps, collision_buffer=None):
        grid = FakeRobotGrid(fps)
        grids.append(grid)
        return grid

    mocker.patch(
        "jaeger.actor.commands.home.get_robot_grid",
        side_effect=get_robot_grid,
    )
    get_path_pair = mocker.patch(
        "jaeger.actor.commands.home.get_path_pair",
        return_value=({"to": True}, {"from": True}, False, []),
    )
    send_trajectory = mocker.patch.object(vfps, "send_trajectory")

    FakeRobotGrid.collided = set()

    yield {
        "grids": grids,
        "get_path_pair": get_path_pair,
        "send_trajectory": send_trajectory,
    }

    FakeRobotGrid.collided = set()


def homed_pids(mock_home, alpha: bool) -> list[int]:
    """Returns the positioners that have been homed in an axis."""

    homed = []
    for pid, home in mock_home.items():
        for call in home.mock_calls:
            if call.kwargs["alpha" if alpha else "beta"] is True:
                homed.append(pid)

    return sorted(homed)


# Generic


async def test_home_unknown_positioner(actor, mock_home):
    command = await invoke(actor, "home alpha 100")
    assert command.status.did_fail

    assert "Unknown positioner 100" in get_errors(actor)[0]


async def test_home_disabled_positioner(actor, mock_home):
    actor.fps[2].disabled = True

    command = await invoke(actor, "home alpha 2")
    assert command.status.did_fail

    assert "disabled positioner 2" in get_errors(actor)[0]


async def test_home_invalid_axis(actor):
    command = await invoke(actor, "home gamma")
    assert command.status.did_fail


# Alpha


async def test_home_alpha(actor, folded, mock_home, mock_goto):
    actor.fps[5].disabled = True

    command = await invoke(actor, "home alpha --start-angle 8")
    assert command.status.did_succeed

    assert homed_pids(mock_home, alpha=True) == [1, 2, 3, 4]
    assert homed_pids(mock_home, alpha=False) == []

    assert mock_goto.call_count == 2

    first_goto = mock_goto.call_args_list[0].args[0]
    assert list(first_goto) == [1, 2, 3, 4]
    assert all(pos == pytest.approx((8.0, 170.0)) for pos in first_goto.values())

    second_goto = mock_goto.call_args_list[1]
    assert list(second_goto.args[0]) == [1, 2, 3, 4]
    assert all(pos == pytest.approx((10, 170)) for pos in second_goto.args[0].values())
    assert second_goto.kwargs["go_cowboy"] is True


async def test_home_alpha_some_positioners(actor, folded, mock_home, mock_goto):
    command = await invoke(actor, "home ALPHA 1 3")
    assert command.status.did_succeed

    assert homed_pids(mock_home, alpha=True) == [1, 3]
    assert list(mock_goto.call_args_list[0].args[0]) == [1, 3]


async def test_home_alpha_dry_run(actor, folded, mock_home, mock_goto):
    command = await invoke(actor, "home alpha --dry-run")
    assert command.status.did_succeed

    assert homed_pids(mock_home, alpha=True) == []
    assert mock_goto.call_count == 2
    assert any("dry run" in text for text in get_texts(actor, "w"))


async def test_home_alpha_not_folded(actor, mock_home, mock_goto):
    # Positioners are at (0, 0).
    command = await invoke(actor, "home alpha")
    assert command.status.did_fail

    assert "not safely folded" in get_errors(actor)[0]
    mock_goto.assert_not_called()


@pytest.mark.parametrize("error", [TrajectoryError, FPSLockedError])
@pytest.mark.parametrize("fail_call", [0, 1])
async def test_home_alpha_goto_fails(
    actor,
    folded,
    mock_home,
    mock_goto,
    fail_call,
    error,
):
    side_effect = [None, None]
    side_effect[fail_call] = error("collision")
    mock_goto.side_effect = side_effect

    command = await invoke(actor, "home alpha")
    assert command.status.did_fail

    assert "Trajectory failed" in get_errors(actor)[0]
    assert homed_pids(mock_home, alpha=True) == (
        [] if fail_call == 0 else [1, 2, 3, 4, 5]
    )


# Beta


async def test_home_beta(actor, folded, mock_home, mock_goto, mock_kaiju):
    FakeRobotGrid.collided = {2}

    command = await invoke(actor, "home beta")
    assert command.status.did_succeed

    assert homed_pids(mock_home, alpha=False) == [1, 2, 3, 4, 5]
    assert homed_pids(mock_home, alpha=True) == []

    # Phase 1 homes 1, 3, 4, 5, and phase 2 homes 2.
    assert [sorted(call.args[0]) for call in mock_goto.call_args_list] == [
        [1, 3, 4, 5],
        [2],
    ]

    # Two trajectories per phase (to the start position and unwind).
    assert mock_kaiju["send_trajectory"].call_count == 4

    grid1, grid2, unwind1, unwind2 = mock_kaiju["grids"]

    # In phase 1 robot 2 was moved to beta=180.
    assert grid1.robotDict[1].beta == 5.0
    assert grid1.robotDict[2].beta == 180.0

    # Phase 2 grid: robots homed in phase 1 have zero beta offset.
    assert grid2.robotDict[1].betaOffDeg == 0.0
    assert grid2.robotDict[2].betaOffDeg == 1.0
    assert grid2.robotDict[2].beta == 5.0

    # The unwind grids zero the offsets of the homed robots.
    assert all(robot.betaOffDeg == 0.0 for robot in unwind2.robotDict.values())
    assert unwind1.robotDict[2].betaOffDeg == 1.0
    assert all(
        robot.destination == (10.0, 170.0) for robot in unwind1.robotDict.values()
    )


async def test_home_beta_dry_run(actor, folded, mock_home, mock_goto, mock_kaiju):
    command = await invoke(actor, "home beta --dry-run")
    assert command.status.did_succeed

    assert homed_pids(mock_home, alpha=False) == []

    _, grid2, unwind1 = mock_kaiju["grids"]
    assert all(robot.betaOffDeg == 1.0 for robot in grid2.robotDict.values())
    assert all(robot.betaOffDeg == 1.0 for robot in unwind1.robotDict.values())

    assert any("dry run" in text for text in get_texts(actor, "w"))
    assert any("No selected positioners in phase 2" in t for t in get_texts(actor))


async def test_home_beta_skip_phase_1(actor, folded, mock_home, mock_goto, mock_kaiju):
    FakeRobotGrid.collided = {2}

    command = await invoke(actor, "home beta --skip-phase-1")
    assert command.status.did_succeed

    assert homed_pids(mock_home, alpha=False) == [2]
    assert any("No selected positioners in phase 1" in t for t in get_texts(actor))


async def test_home_beta_disabled(actor, folded, mock_home, mock_goto, mock_kaiju):
    actor.fps[4].disabled = True

    command = await invoke(actor, "home beta")
    assert command.status.did_succeed

    assert homed_pids(mock_home, alpha=False) == [1, 2, 3, 5]

    # The disabled robot is not moved in the phase 1 grid.
    grid1 = mock_kaiju["grids"][0]
    assert grid1.robotDict[4].beta == 170.0


async def test_home_beta_not_folded(actor, mock_home, mock_kaiju):
    command = await invoke(actor, "home beta")
    assert command.status.did_fail

    assert "not folded" in get_errors(actor)[0]
    assert homed_pids(mock_home, alpha=False) == []


@pytest.mark.parametrize("phase", [1, 2])
async def test_home_beta_path_generation_fails(
    actor,
    folded,
    mock_home,
    mock_goto,
    mock_kaiju,
    phase,
):
    # Phase 2 paths are calculated first.
    side_effect = [({}, {}, False, []), ({}, {}, False, [])]
    side_effect[2 - phase] = ({}, {}, True, [1])
    mock_kaiju["get_path_pair"].side_effect = side_effect

    command = await invoke(actor, "home beta")
    assert command.status.did_fail

    assert f"beta homing phase {phase}" in get_errors(actor)[0]
    assert homed_pids(mock_home, alpha=False) == []


@pytest.mark.parametrize("phase", [1, 2])
async def test_home_beta_trajectory_fails(
    actor,
    folded,
    mock_home,
    mock_goto,
    mock_kaiju,
    phase,
):
    FakeRobotGrid.collided = {2}

    # Fail the first trajectory of the phase.
    side_effect = [None] * 4
    side_effect[2 * (phase - 1)] = TrajectoryError("collision")
    mock_kaiju["send_trajectory"].side_effect = side_effect

    command = await invoke(actor, "home beta")
    assert command.status.did_fail

    assert f"Phase {phase} homing failed" in get_errors(actor)[0]


async def test_home_beta_unwind_fails(actor, folded, mock_home, mock_goto, mock_kaiju):
    mock_kaiju["send_trajectory"].side_effect = [None, TrajectoryError("collision")]

    command = await invoke(actor, "home beta")
    assert command.status.did_fail

    assert "Phase 1 homing failed" in get_errors(actor)[0]
    assert homed_pids(mock_home, alpha=False) == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("error", [TrajectoryError, FPSLockedError])
async def test_home_beta_goto_fails(
    actor,
    folded,
    mock_home,
    mock_goto,
    mock_kaiju,
    error,
):
    mock_goto.side_effect = error("collision")

    command = await invoke(actor, "home beta")
    assert command.status.did_fail

    assert "Phase 1 homing failed" in get_errors(actor)[0]


async def test_home_beta_deadlocks(actor, folded, mock_home, mock_goto, mock_kaiju):
    # The phase 1 and 2 paths and the phase 1 unwind with deadlocks.
    mock_kaiju["get_path_pair"].side_effect = [
        ({}, {}, False, []),
        ({}, {}, False, []),
        ({}, {}, True, [3]),
    ]

    command = await invoke(actor, "home beta")
    assert command.status.did_fail

    assert "Failed to unwind robots [3]" in get_errors(actor)[0]
    assert any("Deadlocks found" in text for text in get_texts(actor, "w"))

    # The unwind trajectory is still sent.
    assert mock_kaiju["send_trajectory"].call_count == 2


# check_positions


@pytest.mark.parametrize(
    "limits,result",
    [
        ({"alpha_min": 5, "alpha_max": 15}, True),
        ({"alpha_min": 15, "alpha_max": 20}, False),
        ({"alpha_min": 0, "alpha_max": 5}, False),
        ({"beta_min": 165, "beta_max": 175}, True),
        ({"beta_min": 175, "beta_max": 180}, False),
        ({"alpha_min": 5, "alpha_max": 15, "beta_min": 100, "beta_max": 160}, False),
        ({}, True),
    ],
)
async def test_check_positions(vfps, folded, limits, result):
    assert (await check_positions(vfps, **limits)) is result
