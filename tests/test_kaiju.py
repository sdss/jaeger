#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_kaiju.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import warnings

import numpy
import pytest

from jaeger import config
from jaeger import kaiju as jkaiju
from jaeger.exceptions import JaegerError, JaegerUserWarning, TrajectoryError
from jaeger.fps import FPS
from jaeger.kaiju import (
    check_trajectory,
    decollide,
    decollide_in_executor,
    dump_robot_grid,
    explode,
    get_path_pair,
    get_path_pair_in_executor,
    get_robot_grid,
    get_snapshot,
    get_snapshot_async,
    get_trajectory_speed,
    load_robot_grid,
    rescale_trajectory,
    set_trajectory_speed,
    unwind,
)
from jaeger.testing import MockFPS


ALPHA0, BETA0 = config["kaiju"]["lattice_position"]

# A robot that exists in the APO wok calibration and that is collided (with a
# fiducial or GFA) when fully extended at (0, 0).
COLLIDED_ROBOT = 3


async def _run_sync(fn, *args, executor=None, **kwargs):
    """Replacement for ``run_in_executor`` that runs the function synchronously."""

    return fn(*args, **kwargs)


@pytest.fixture()
def sync_executor(monkeypatch):
    """Runs the kaiju executor functions in the main process.

    The process pool executor is slow to spin up and is tested separately.

    """

    monkeypatch.setattr(jkaiju, "run_in_executor", _run_sync)


@pytest.fixture()
def folded_fps():
    """A mock FPS with all the positioners folded."""

    fps = MockFPS("APO")
    fps.initialised = True

    yield fps

    fps.discard()


@pytest.fixture()
def grid():
    """A folded robot grid with a fixed seed."""

    return get_robot_grid(None, seed=42)


def _positions(fps: MockFPS):
    return {pid: (pos.alpha, pos.beta) for pid, pos in fps.items()}


def _displacement(path: dict) -> float:
    """Returns the maximum displacement of either arm in a robot path."""

    return max(abs(path[arm][-1][0] - path[arm][0][0]) for arm in ["alpha", "beta"])


class FakeRobot:
    def __init__(self, isOffline=False):
        self.alpha = 0.0
        self.beta = 0.0
        self.isOffline = isOffline

    def setAlphaBeta(self, alpha, beta):
        self.alpha = alpha
        self.beta = beta


class FakeGrid:
    """A minimal stand-in for a kaiju grid to drive branches kaiju cannot easily
    reproduce (for example a failed per-robot decollision followed by a successful
    full-grid decollision, or a path generation deadlock).

    """

    def __init__(self, collided=None, did_fail=False, deadlocks=None):
        self.collided = set(collided or [])
        self.robotDict = {pid: FakeRobot() for pid in self.collided}
        self.didFail = did_fail
        self._deadlocks = deadlocks or []
        self.decollide_grid_called = False
        self.path_pair_called = False

    def getCollidedRobotList(self):
        return sorted(self.collided)

    def isCollided(self, robot_id):
        return robot_id in self.collided

    def decollideRobot(self, robot_id):
        # Per-robot decollision never succeeds.
        pass

    def decollideGrid(self):
        self.decollide_grid_called = True
        self.collided = set()

    def pathGenGreedy(self, **kwargs):
        pass

    def pathGenMDP2(self, **kwargs):
        pass

    def deadlockedRobots(self):
        return self._deadlocks

    def getPathPair(self, **kwargs):
        self.path_pair_called = True
        return ({1: "to"}, {1: "from"})


def test_get_robot_grid(grid):
    assert len(grid.robotDict) == 500
    assert grid.collisionBuffer == config["kaiju"]["collision_buffer"]

    for robot in grid.robotDict.values():
        assert (robot.alpha, robot.beta) == pytest.approx((ALPHA0, BETA0))
        assert (robot.destinationAlpha, robot.destinationBeta) == pytest.approx(
            (ALPHA0, BETA0)
        )
        assert robot.isOffline is False

    assert grid.getCollidedRobotList() == []


def test_get_robot_grid_no_seed():
    grid = get_robot_grid(None, collision_buffer=2.5)
    assert grid.collisionBuffer == 2.5


def test_get_robot_grid_bad_collision_buffer():
    with pytest.raises(JaegerError, match="Invalid collision buffer"):
        get_robot_grid(None, collision_buffer=1.0)


def test_get_robot_grid_disabled():
    fps = MockFPS("APO", {16: {"alpha": 90.0, "beta": 175.0, "disabled": True}})

    try:
        grid = get_robot_grid(fps, seed=1)
    finally:
        fps.discard()

    robot = grid.robotDict[16]
    assert robot.isOffline is True
    assert (robot.alpha, robot.beta) == pytest.approx((90.0, 175.0))
    assert (robot.destinationAlpha, robot.destinationBeta) == pytest.approx(
        (90.0, 175.0)
    )

    # Enabled robots are set to the lattice position.
    assert grid.robotDict[40].isOffline is False
    assert grid.robotDict[40].alpha == pytest.approx(ALPHA0)


def test_dump_load_robot_grid(grid):
    grid.robotDict[16].setAlphaBeta(45.0, 170.0)
    grid.robotDict[16].setDestinationAlphaBeta(50.0, 175.0)
    grid.robotDict[40].isOffline = True

    data = dump_robot_grid(grid)

    assert data["collision_buffer"] == grid.collisionBuffer
    assert data["grid"][16] == pytest.approx((45.0, 170.0, 50.0, 175.0, False))
    assert data["grid"][40][4] is True

    new_grid = load_robot_grid(data)
    assert new_grid.collisionBuffer == grid.collisionBuffer
    assert new_grid.robotDict[16].alpha == pytest.approx(45.0)
    assert new_grid.robotDict[16].destinationAlpha == pytest.approx(50.0)
    assert new_grid.robotDict[40].isOffline is True
    assert new_grid.robotDict[3].isOffline is False

    # Without set_destination the destination is the lattice position.
    new_grid = load_robot_grid(data, set_destination=False)
    assert new_grid.robotDict[16].alpha == pytest.approx(45.0)
    assert new_grid.robotDict[16].destinationAlpha == pytest.approx(ALPHA0)


def test_decollide_not_collided(grid):
    new_grid, decollided = decollide(grid)

    assert new_grid is grid
    assert decollided == []


def test_decollide_mutually_exclusive(grid):
    with pytest.raises(JaegerError, match="mutually exclusive"):
        decollide(grid, data=dump_robot_grid(grid))


@pytest.mark.parametrize("simple", [False, True])
def test_decollide(grid, simple):
    grid.robotDict[COLLIDED_ROBOT].setAlphaBeta(0.0, 0.0)
    assert grid.getCollidedRobotList() == [COLLIDED_ROBOT]

    new_grid, decollided = decollide(grid, simple=simple)

    assert new_grid is grid
    assert decollided == [COLLIDED_ROBOT]
    assert grid.getCollidedRobotList() == []

    # Only the collided robot has been moved.
    assert grid.robotDict[40].alpha == pytest.approx(ALPHA0)
    assert grid.robotDict[COLLIDED_ROBOT].alpha != pytest.approx(0.0) or (
        grid.robotDict[COLLIDED_ROBOT].beta != pytest.approx(0.0)
    )


@pytest.mark.parametrize("simple", [False, True])
def test_decollide_data(grid, simple):
    grid.robotDict[COLLIDED_ROBOT].setAlphaBeta(0.0, 0.0)

    data, decollided = decollide(data=dump_robot_grid(grid), simple=simple)

    assert isinstance(data, dict)
    assert decollided == [COLLIDED_ROBOT]
    assert load_robot_grid(data).getCollidedRobotList() == []


def test_decollide_priority_order(grid):
    # Use a random seed and random positions to create several collisions.
    numpy.random.seed(1)
    for robot in grid.robotDict.values():
        robot.setAlphaBeta(numpy.random.uniform(0, 360), numpy.random.uniform(0, 180))

    collided = grid.getCollidedRobotList()
    assert len(collided) > 1

    # Decolliding the first robot in the priority list last, it should not need
    # to move if the other robots are moved out of the way first.
    _, decollided = decollide(grid, priority_order=[collided[0]])

    assert grid.getCollidedRobotList() == []
    assert len(decollided) > 0


def test_decollide_offline_fails(grid):
    grid.robotDict[COLLIDED_ROBOT].setAlphaBeta(0.0, 0.0)
    grid.robotDict[COLLIDED_ROBOT].isOffline = True

    with pytest.raises(JaegerError, match="Failed decolliding grid"):
        decollide(grid)

    # The offline robot has not been moved.
    assert grid.robotDict[COLLIDED_ROBOT].alpha == pytest.approx(0.0)


def test_decollide_simple_fails():
    fake = FakeGrid(collided=[1])
    fake.decollideGrid = lambda: None  # Grid decollision does not work.

    with pytest.raises(JaegerError, match="Failed decolliding grid"):
        decollide(fake, simple=True)  # type: ignore


def test_decollide_fallback_fails():
    fake = FakeGrid(collided=[1])
    fake.decollideGrid = lambda: None

    with (
        pytest.warns(JaegerUserWarning, match="Attempting full grid decollision"),
        pytest.raises(JaegerError, match="Failed decolliding grid"),
    ):
        decollide(fake, decollide_grid_fallback=True)  # type: ignore


def test_decollide_fallback_succeeds():
    fake = FakeGrid(collided=[1, 2])

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", JaegerUserWarning)
        grid, decollided = decollide(fake, decollide_grid_fallback=True)  # type: ignore

    assert fake.decollide_grid_called
    assert grid is fake
    assert decollided == [1, 2]


def test_get_path_pair_mutually_exclusive(grid):
    with pytest.raises(JaegerError, match="mutually exclusive"):
        get_path_pair(grid, data=dump_robot_grid(grid))


def test_get_path_pair_invalid_mode(grid):
    with pytest.raises(ValueError, match="Invalid path_generation_mode"):
        get_path_pair(grid, path_generation_mode="bad_mode")


@pytest.mark.parametrize("mode", ["greedy", "mdp"])
def test_get_path_pair(grid, mode):
    grid.robotDict[16].setAlphaBeta(30.0, 175.0)

    to_dest, from_dest, did_fail, deadlocks = get_path_pair(
        grid,
        path_generation_mode=mode,
    )

    assert did_fail is False
    assert deadlocks == []
    assert to_dest is not None and from_dest is not None
    assert len(to_dest) == 500

    # The path for robot 16 goes from the current position to the lattice.
    alpha_path = to_dest[16]["alpha"]
    beta_path = to_dest[16]["beta"]
    assert alpha_path[0][0] == pytest.approx(30.0, abs=0.1)
    assert beta_path[0][0] == pytest.approx(175.0, abs=0.1)
    assert alpha_path[-1][0] == pytest.approx(ALPHA0, abs=0.1)
    assert beta_path[-1][0] == pytest.approx(BETA0, abs=0.1)

    # And the reverse path goes back.
    assert from_dest[16]["alpha"][-1][0] == pytest.approx(30.0, abs=0.1)

    # Times are monotonically increasing.
    times = [point[1] for point in alpha_path]
    assert times == sorted(times)


def test_get_path_pair_default_mode(grid, monkeypatch):
    monkeypatch.setitem(config["kaiju"], "default_path_generator", "greedy")

    to_dest, _, did_fail, _ = get_path_pair(data=dump_robot_grid(grid))

    assert did_fail is False
    assert to_dest is not None and len(to_dest) == 500


def test_get_path_pair_explode(grid):
    data = dump_robot_grid(grid)

    to_dest, _, did_fail, deadlocks = get_path_pair(
        data=data,
        path_generation_mode="explode",
        explode_deg=5,
    )

    assert did_fail is False
    assert deadlocks == []
    assert to_dest is not None

    # In explode mode all the robots move away from each other.
    assert _displacement(to_dest[16]) > 0.1
    assert _displacement(to_dest[40]) > 0.1


def test_get_path_pair_explode_one(grid):
    to_dest, _, _, _ = get_path_pair(
        grid,
        path_generation_mode="explode_one",
        explode_deg=10,
        explode_positioner_id=16,
    )

    assert to_dest is not None

    # Only the exploded robot moves.
    assert _displacement(to_dest[16]) > 0.1
    assert _displacement(to_dest[40]) == pytest.approx(0, abs=0.01)


@pytest.mark.parametrize("mode", ["greedy", "mdp"])
def test_get_path_pair_did_fail(mode):
    fake = FakeGrid(did_fail=True, deadlocks=[5, 6])

    result = get_path_pair(fake, path_generation_mode=mode)  # type: ignore

    assert result == (None, None, True, [5, 6])
    assert fake.path_pair_called is False


def test_get_path_pair_did_fail_ignore():
    fake = FakeGrid(did_fail=True, deadlocks=[5])

    result = get_path_pair(
        fake,  # type: ignore
        path_generation_mode="greedy",
        ignore_did_fail=True,
    )

    assert result == ({1: "to"}, {1: "from"}, True, [5])


async def test_get_path_pair_in_executor(grid):
    # This test uses a real process pool executor.
    grid.robotDict[16].setAlphaBeta(90.0, 175.0)

    to_dest, _, did_fail, _ = await get_path_pair_in_executor(
        grid,
        path_generation_mode="greedy",
    )

    assert did_fail is False
    assert to_dest is not None
    assert to_dest[16]["alpha"][0][0] == pytest.approx(90.0, abs=0.1)


async def test_decollide_in_executor(grid, sync_executor):
    grid.robotDict[COLLIDED_ROBOT].setAlphaBeta(0.0, 0.0)

    new_grid, decollided = await decollide_in_executor(grid)

    assert new_grid is not grid
    assert decollided == [COLLIDED_ROBOT]
    assert new_grid.getCollidedRobotList() == []


# Some robots that are not folded. Unwinding a fully random grid is slow.
UNFOLDED = {16: (30.0, 175.0), 40: (25.0, 165.0)}


@pytest.mark.parametrize("force", [False, True])
async def test_unwind(sync_executor, folded_fps, force):
    positions = {**_positions(folded_fps), **UNFOLDED}

    to_dest = await unwind(positions, force=force)

    assert to_dest is not None
    assert len(to_dest) == len(folded_fps)

    for pid, (alpha, beta) in UNFOLDED.items():
        assert to_dest[pid]["alpha"][0][0] == pytest.approx(alpha, abs=0.1)
        assert to_dest[pid]["beta"][0][0] == pytest.approx(beta, abs=0.1)
        assert to_dest[pid]["alpha"][-1][0] == pytest.approx(ALPHA0, abs=0.1)
        assert to_dest[pid]["beta"][-1][0] == pytest.approx(BETA0, abs=0.1)


async def test_unwind_disabled(sync_executor, folded_fps):
    positions = {**_positions(folded_fps), **UNFOLDED}

    to_dest = await unwind(positions, disabled=[16])

    assert to_dest is not None

    # Offline robots are not included in the paths and are not moved.
    assert 16 not in to_dest
    assert to_dest[40]["alpha"][-1][0] == pytest.approx(ALPHA0, abs=0.1)


async def test_unwind_fails(mocker):
    run = mocker.patch.object(
        jkaiju,
        "run_in_executor",
        return_value=(None, None, True, [16, 40]),
    )

    with pytest.raises(TrajectoryError, match="2 deadlocks were found"):
        await unwind({16: (0.0, 180.0), 40: (0.0, 180.0)})

    kwargs = run.call_args.kwargs
    assert kwargs["path_generation_mode"] is None
    assert kwargs["ignore_did_fail"] is False
    assert kwargs["stop_if_deadlock"] is False
    assert kwargs["data"]["grid"][16] == (0.0, 180.0, ALPHA0, BETA0, False)


async def test_unwind_fails_force(mocker):
    run = mocker.patch.object(
        jkaiju,
        "run_in_executor",
        return_value=({16: "path"}, None, True, [16]),
    )
    log_warning = mocker.patch.object(jkaiju.log, "warning")

    result = await unwind({16: (0.0, 180.0)}, force=True, disabled=[16])

    assert result == {16: "path"}
    log_warning.assert_called_once()

    kwargs = run.call_args.kwargs
    assert kwargs["path_generation_mode"] == "greedy"
    assert kwargs["ignore_did_fail"] is True
    assert kwargs["stop_if_deadlock"] is True
    assert kwargs["data"]["grid"][16][4] is True


@pytest.mark.parametrize("positioner_id", [None, 16])
async def test_explode(sync_executor, folded_fps, positioner_id):
    to_dest = await explode(
        _positions(folded_fps),
        explode_deg=10.0,
        positioner_id=positioner_id,
    )

    assert to_dest is not None

    assert _displacement(to_dest[16]) > 0.1
    if positioner_id is None:
        assert _displacement(to_dest[40]) > 0.1
    else:
        assert _displacement(to_dest[40]) == pytest.approx(0, abs=0.01)


@pytest.mark.parametrize("use_data", [False, True])
def test_get_snapshot_async(grid, tmp_path, use_data):
    path = tmp_path / "snapshot.png"

    if use_data:
        get_snapshot_async(str(path), data=dump_robot_grid(grid))
    else:
        get_snapshot_async(str(path), robot_grid=grid, highlight=16, title="Title")

    assert path.exists()


def test_get_snapshot_async_mutually_exclusive(grid, tmp_path):
    with pytest.raises(JaegerError, match="mutually exclusive"):
        get_snapshot_async(
            str(tmp_path / "snapshot.png"),
            robot_grid=grid,
            data=dump_robot_grid(grid),
        )


async def test_get_snapshot(folded_fps, tmp_path, mocker, sync_executor):
    folded_fps[16].disabled = True
    update_position = mocker.spy(folded_fps, "update_position")

    path = tmp_path / "snapshot.png"
    assert await get_snapshot(str(path), fps=folded_fps, highlight=16) is True

    assert path.exists()
    update_position.assert_called_once()


@pytest.mark.parametrize("show_disabled", [True, False])
async def test_get_snapshot_positions(folded_fps, tmp_path, mocker, show_disabled):
    folded_fps[16].disabled = True

    run = mocker.patch.object(jkaiju, "run_in_executor")

    positions = {pid: {"alpha": 20.0, "beta": 160.0} for pid in folded_fps}
    path = str(tmp_path / "snapshot.png")

    assert await get_snapshot(
        path,
        fps=folded_fps,
        positions=positions,
        collision_buffer=2.5,
        title="title",
        show_disabled=show_disabled,
    )

    args = run.call_args.args
    kwargs = run.call_args.kwargs

    assert args == (jkaiju.get_snapshot_async, path)
    assert kwargs["title"] == "title"
    assert kwargs["data"]["collision_buffer"] == 2.5
    assert kwargs["data"]["grid"][16] == (20.0, 160.0, 0, 0, show_disabled)
    assert kwargs["data"]["grid"][40] == (20.0, 160.0, 0, 0, False)


async def test_get_snapshot_default_fps(folded_fps, tmp_path, mocker):
    mocker.patch.object(FPS, "get_instance", return_value=folded_fps)
    run = mocker.patch.object(jkaiju, "run_in_executor")

    folded_fps.initialised = False
    initialise = mocker.patch.object(folded_fps, "initialise")

    assert await get_snapshot(str(tmp_path / "snapshot.png"))

    initialise.assert_called_once()
    run.assert_called_once()


async def test_get_snapshot_no_positioners(folded_fps, tmp_path):
    folded_fps.clear()

    with pytest.raises(ValueError, match="No positioners connected"):
        await get_snapshot(str(tmp_path / "snapshot.png"), fps=folded_fps)


TRAJECTORY = {
    1: {"alpha": [(10.0, 0.0), (20.0, 1.0)], "beta": [(170.0, 0.0), (160, 1.0)]},
    2: {"alpha": [(30.0, 0.0), (40.0, 1.0)], "beta": [(150.0, 0.0), (160, 1.0)]},
}


async def test_check_trajectory():
    current = {1: (10.0, 170.0), 2: (30.0, 150.0)}
    assert await check_trajectory(TRAJECTORY, current_positions=current) is True

    # Within tolerance.
    current = {1: (10.5, 170.5), 2: (30.0, 150.0)}
    assert await check_trajectory(TRAJECTORY, current_positions=current) is True


async def test_check_trajectory_mismatch():
    current = {1: (10.0, 170.0), 2: (35.0, 150.0)}

    with pytest.warns(JaegerUserWarning, match="do not match"):
        assert await check_trajectory(TRAJECTORY, current_positions=current) is False

    # With a larger tolerance it passes.
    assert await check_trajectory(TRAJECTORY, current_positions=current, atol=6)


async def test_check_trajectory_bad_inputs():
    with pytest.raises(RuntimeError):
        await check_trajectory(TRAJECTORY)

    assert await check_trajectory(TRAJECTORY, current_positions={}) is False

    with pytest.warns(JaegerUserWarning, match="Mismatch between number"):
        assert not await check_trajectory(TRAJECTORY, current_positions={1: (10, 170)})

    current = {1: (10.0, 170.0), 3: (30.0, 150.0)}
    with pytest.warns(JaegerUserWarning, match="Positioner 3 is not in"):
        assert not await check_trajectory(TRAJECTORY, current_positions=current)


async def test_check_trajectory_fps(folded_fps):
    folded_fps[16].disabled = True

    trajectory = {
        pid: {"alpha": [(ALPHA0, 0.0)], "beta": [(BETA0, 0.0)]}
        for pid in folded_fps
        if pid != 16
    }

    assert await check_trajectory(trajectory, fps=folded_fps) is True


def _max_time(trajectory) -> float:
    """Returns the time of the last point of a trajectory."""

    return max(
        points[-1][1] for arms in trajectory.values() for points in arms.values()
    )


def test_set_trajectory_speed():
    default = config["kaiju"]["speed"]
    assert get_trajectory_speed() == default

    set_trajectory_speed(default / 2)
    assert get_trajectory_speed() == default / 2
    assert config["kaiju"]["speed"] == default

    set_trajectory_speed(None)
    assert get_trajectory_speed() == default


@pytest.mark.parametrize("speed", [-1, 0, 0.05, 2.1, 1000, float("nan")])
def test_set_trajectory_speed_invalid(speed):
    with pytest.raises(JaegerError, match="Invalid speed"):
        set_trajectory_speed(speed)

    assert get_trajectory_speed() == config["kaiju"]["speed"]


def test_rescale_trajectory(grid):
    """Rescaling is the same as generating the trajectory with the new speed."""

    grid.robotDict[16].setAlphaBeta(30.0, 175.0)

    get_path_pair(grid, path_generation_mode="greedy")
    kwargs = {"smoothPoints": 21, "pathDelay": config["kaiju"]["path_delay"]}
    fast = grid.getPathPair(speed=2, **kwargs)
    slow = grid.getPathPair(speed=0.5, **kwargs)

    for fast_trajectory, slow_trajectory in zip(fast, slow):
        rescaled = rescale_trajectory(fast_trajectory, 2, 0.5)
        assert rescaled is not None
        assert _max_time(rescaled) > 3 * _max_time(fast_trajectory)

        assert rescaled.keys() == slow_trajectory.keys()
        for pid, arms in rescaled.items():
            for arm, points in arms.items():
                expected = numpy.array(slow_trajectory[pid][arm])
                assert numpy.array(points) == pytest.approx(expected)

    assert rescale_trajectory(None, 2, 1) is None


async def test_trajectory_speed_in_executor(folded_fps):
    """The speed is used by functions that run in a different process."""

    positions = _positions(folded_fps)
    positions[16] = (30.0, 175.0)

    fast = await unwind(positions)
    set_trajectory_speed(0.5)
    slow = await unwind(positions)

    delay = config["kaiju"]["path_delay"]
    assert _max_time(slow) - delay == pytest.approx(
        4 * (_max_time(fast) - delay),
        rel=0.1,
    )
