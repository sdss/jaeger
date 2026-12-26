#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2019-11-24
# @Filename: test_trajectory.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from jaeger import config
from jaeger.commands import CommandID
from jaeger.commands import trajectory as trajectory_module
from jaeger.commands.trajectory import (
    SendNewTrajectory,
    SendTrajectoryData,
    Trajectory,
    TrajectoryDataEnd,
    dump_trajectory,
    get_poll_delay,
    send_trajectory,
)
from jaeger.exceptions import JaegerError, JaegerUserWarning, TrajectoryError
from jaeger.maskbits import FPSStatus, PositionerStatus, ResponseCode
from jaeger.utils import bytes_to_int


# Need to mark all tests with positioners to make sure they are created,
# and with asyncio to allow execution of coroutines.
pytestmark = [pytest.mark.usefixtures("vpositioners"), pytest.mark.asyncio]


async def test_send_trajectory(vfps, vpositioners):
    traj = await vfps.send_trajectory(
        {
            1: {
                "alpha": [(1, 0.5), (2, 0.9)],
                "beta": [(1, 0.5), (3, 0.9)],
            }
        },
        use_sync_line=False,
        save_snapshot=False,
    )

    assert isinstance(traj, Trajectory)
    assert traj.failed is False
    assert traj.dump_file is not None and traj.dump_file.exists()

    assert vpositioners[1].position == pytest.approx((2, 3), abs=0.01)
    assert vfps[1].position == pytest.approx((2, 3), abs=0.01)


async def test_disabled_positioner_fails(vfps):
    await vfps.initialise()
    vfps[1].disabled = True

    with pytest.raises(TrajectoryError) as err:
        await send_trajectory(
            vfps,
            {
                1: {
                    "alpha": [(1, 1), (2, 2)],
                    "beta": [(1, 1), (2, 2)],
                }
            },
            use_sync_line=False,
        )

        assert isinstance(err.trajectory, Trajectory)  # type: ignore

    assert "positioner_id=1 is disabled" in str(err)


async def test_send_out_of_limits(vfps):
    traj = Trajectory(
        vfps,
        {
            1: {
                "alpha": [(1000, 1), (2, 2)],
                "beta": [(1, 1), (2, 2)],
            }
        },
    )

    with pytest.raises(TrajectoryError, match="SEND_TRAJECTORY_DATA command failed"):
        await traj.send(allow_retry=False)

    assert traj.failed
    assert traj.failed_positioners == {1: "VALUE_OUT_OF_RANGE"}


@pytest.mark.parametrize("beta,safe_mode", [(150, True), (160, {"min_beta": 170})])
async def test_validate_safe_mode(vfps, monkeypatch, beta, safe_mode):
    monkeypatch.setitem(config, "safe_mode", safe_mode)

    await vfps.initialise()

    with pytest.raises(JaegerError) as err:
        await send_trajectory(
            vfps,
            {
                1: {
                    "alpha": [(beta, 1), (2, 2)],
                    "beta": [(1, 1), (2, 2)],
                }
            },
        )

    assert "safe mode is on" in str(err)


MOTOR_STEPS = config["positioner"]["motor_steps"]
TIME_STEP = config["positioner"]["time_step"]

# A short trajectory for positioner 1 and a different one for positioner 2.
TRAJ_1 = {"alpha": [(1.0, 0.1), (2.0, 0.5)], "beta": [(1.0, 0.1), (3.0, 0.9)]}
TRAJ_2 = {"alpha": [(1.0, 0.1), (5.0, 0.8)], "beta": [(1.0, 0.1), (4.0, 0.6)]}


@pytest.fixture(autouse=True)
async def stop_pollers(vfps, vpositioners):
    """Stops the pollers.

    The status poller issues broadcasts that compete for the UID pool with the
    trajectory commands, which delays them by one second.

    """

    await vfps.pollers.stop()


@pytest.fixture()
def no_stop(vfps, mocker):
    """Mocks `.FPS.stop_trajectory` for tests in which it is not relevant."""

    yield mocker.patch.object(vfps, "stop_trajectory", autospec=True)


def override_reply(
    monkeypatch: pytest.MonkeyPatch,
    vpositioner,
    command_id: CommandID,
    response_code: ResponseCode | None = None,
    times: int | None = None,
):
    """Overrides how a virtual positioner replies to a command.

    If ``response_code=None`` the positioner does not reply. Otherwise replies
    with the response code. After ``times`` overrides, the original behaviour
    is restored.

    """

    original = vpositioner.process_message
    counter = {"n": 0}

    async def process_message(msg, positioner_id, cid, uid):
        if cid == command_id and (times is None or counter["n"] < times):
            counter["n"] += 1
            if response_code is not None:
                vpositioner.reply(cid, uid, response_code=response_code)
            return

        await original(msg, positioner_id, cid, uid)

    monkeypatch.setattr(vpositioner, "process_message", process_message)

    return counter


def test_trajectory_from_yaml(vfps, tmp_path):
    path = tmp_path / "trajectory.yaml"
    path.write_text(yaml.dump({1: TRAJ_1}))

    traj = Trajectory(vfps, str(path))

    assert list(traj.trajectories) == [1]
    assert [list(point) for point in traj.trajectories[1]["alpha"]] == [
        [1.0, 0.1],
        [2.0, 0.5],
    ]


async def test_trajectory_from_json_dump(vfps, tmp_path, no_stop):
    # Dump a trajectory and reload it from the dump file.
    path = tmp_path / "trajectory.json"
    dump_trajectory(Trajectory(vfps, {1: TRAJ_1}), path=path)

    traj = Trajectory(vfps, path)

    assert await traj.send(allow_retry=False)
    assert list(traj.trajectories) == [1]


def test_trajectory_from_json(vfps, tmp_path):
    path = tmp_path / "trajectory.json"
    path.write_text(json.dumps({"trajectory": {"1": TRAJ_1}}))

    traj = Trajectory(vfps, path)

    assert list(traj.trajectories) == [1]
    assert traj.trajectories[1]["alpha"] == [[1.0, 0.1], [2.0, 0.5]]


def test_trajectory_string_pids(vfps):
    traj = Trajectory(vfps, {"1": TRAJ_1, "2": TRAJ_2})  # type: ignore

    assert list(traj.trajectories) == [1, 2]


def test_trajectory_invalid_pids(vfps):
    with pytest.raises(TrajectoryError, match="Invalid positioner IDs"):
        Trajectory(vfps, {"abc": TRAJ_1})  # type: ignore


def test_trajectory_invalid_data(vfps):
    with pytest.raises(TrajectoryError, match="invalid trajectory data"):
        Trajectory(vfps, [1, 2, 3])  # type: ignore


def test_trajectory_empty(vfps):
    with pytest.raises(TrajectoryError, match="trajectory is empty"):
        Trajectory(vfps, {})


def test_trajectory_duplicate(vfps):
    with pytest.raises(TrajectoryError, match="Duplicate positioner trajectories"):
        Trajectory(vfps, {1: TRAJ_1, "1": TRAJ_1})  # type: ignore


def test_trajectory_missing_arm(vfps):
    with pytest.raises(TrajectoryError, match="Positioner 1 missing alpha") as err:
        Trajectory(vfps, {1: {"alpha": TRAJ_1["alpha"]}})

    assert err.value.trajectory is not None
    assert err.value.trajectory.failed_positioners == {1: "NO_DATA"}


def test_trajectory_safe_mode(vfps, monkeypatch):
    monkeypatch.setitem(config, "safe_mode", True)

    traj = {1: {"alpha": [(1.0, 0.1)], "beta": [(159.0, 0.1), (170.0, 1.0)]}}
    with pytest.raises(TrajectoryError, match="beta < 160") as err:
        Trajectory(vfps, traj)

    assert err.value.trajectory is not None
    assert err.value.trajectory.failed_positioners == {1: "SAFE_MODE"}

    # Beta above the limit is fine.
    traj = {1: {"alpha": [(1.0, 0.1)], "beta": [(165.0, 0.1), (170.0, 1.0)]}}
    Trajectory(vfps, traj)


def test_trajectory_dump_file_sequence(vfps):
    traj1 = Trajectory(vfps, {1: TRAJ_1})
    assert traj1.dump_file is not None
    traj1.dump_trajectory()

    traj2 = Trajectory(vfps, {1: TRAJ_1})
    assert traj2.dump_file is not None

    seq1 = int(traj1.dump_file.stem.split("-")[-1])
    seq2 = int(traj2.dump_file.stem.split("-")[-1])
    assert seq2 == seq1 + 1


def test_dump_trajectory(vfps, tmp_path):
    traj = Trajectory(vfps, {1: TRAJ_1}, extra_dump_data={"key": "value"})
    traj.failed_positioners = {1: "TIMED_OUT"}
    traj.failed = True

    command = MagicMock()
    path = tmp_path / "subdir" / "dump.json"
    dump_trajectory(traj, path=str(path), command=command)

    data = json.loads(path.read_text())
    assert data["success"] is False
    assert data["extra"] == {"key": "value"}
    assert data["trajectory"]["1"] == {
        "alpha": [[1.0, 0.1], [2.0, 0.5]],
        "beta": [[1.0, 0.1], [3.0, 0.9]],
    }
    assert data["failed_positioners"] == {"1": "TIMED_OUT"}
    assert data["final_positions"]["1"] == [0.0, 0.0]
    assert data["end_time"] is not None

    command.debug.assert_called_once_with(trajectory_dump_file=str(path))


def test_dump_trajectory_no_file(vfps):
    traj = Trajectory(vfps, {1: TRAJ_1})
    traj.dump_file = None

    # Does nothing.
    dump_trajectory(traj)
    assert traj.dump_data["end_time"] is None


async def test_send_locked(vfps, no_stop):
    vfps._locked = True
    vfps.locked_by = [3]

    traj = Trajectory(vfps, {1: TRAJ_1})
    with pytest.raises(TrajectoryError, match=r"FPS is locked by \[3\]"):
        await traj.send()

    no_stop.assert_not_called()


async def test_send_no_status(vfps, no_stop, mocker):
    mocker.patch.object(vfps, "update_status", return_value=False)

    traj = Trajectory(vfps, {1: TRAJ_1})
    with pytest.raises(TrajectoryError, match="Some positioners did not respond"):
        await traj.send()

    assert traj.failed


async def test_send_moving(vfps, vpositioners, no_stop):
    vpositioners[2].status &= ~PositionerStatus.DISPLACEMENT_COMPLETED

    traj = Trajectory(vfps, {1: TRAJ_1})
    with pytest.raises(TrajectoryError, match="The FPS is moving"):
        await traj.send()


async def test_send_not_ready(vfps, vpositioners, no_stop):
    vpositioners[1].status &= ~PositionerStatus.DATUM_BETA_INITIALIZED

    traj = Trajectory(vfps, {1: TRAJ_1})
    with pytest.raises(TrajectoryError, match="positioner_id=1 is not ready"):
        await traj.send()

    assert traj.failed
    assert traj.failed_positioners == {1: "NOT_READY"}


async def test_send(vfps, vpositioners, no_stop):
    traj = Trajectory(vfps, {1: TRAJ_1, 2: TRAJ_2})
    assert await traj.send(allow_retry=False) is True

    assert traj.failed is False
    assert traj.n_points == {1: (2, 2), 2: (2, 2)}
    assert traj.move_time == pytest.approx(0.9)
    assert traj.data_send_time is not None

    # Stops trajectories (without and with clearing the flags) before sending.
    assert [call.kwargs for call in no_stop.call_args_list] == [
        {"wait_for_replies": True},
        {"clear_flags": True, "wait_for_replies": True},
    ]

    # The virtual positioners have received the data.
    assert vpositioners[1]._trajectory_n_points == (2, 2)
    assert [point[0] for point in vpositioners[1]._trajectory_points] == [
        pytest.approx(value, abs=0.01) for value in [1.0, 2.0, 1.0, 3.0]
    ]
    assert vpositioners[2]._trajectory_points[1][0] == pytest.approx(5.0, abs=0.01)

    # But they have not moved.
    assert vpositioners[1].position == (0.0, 0.0)


@pytest.mark.parametrize(
    "status, idle",
    [(FPSStatus.IDLE, True), (FPSStatus.MOVING, False), (FPSStatus.COLLIDED, False)],
)
async def test_send_stop_wait(vfps, no_stop, status, idle):
    vfps.set_status((vfps.status & ~FPSStatus.STATUS_BITS) | status)

    traj = Trajectory(vfps, {1: TRAJ_1})
    await traj.send(allow_retry=False)

    # The fixed wait is only skipped if the positioners were idle.
    assert [call.kwargs for call in no_stop.call_args_list] == [
        {"wait_for_replies": idle},
        {"clear_flags": True, "wait_for_replies": idle},
    ]


async def test_send_many_points(vfps, vpositioners, no_stop):
    # Positioner 1 has more points than trajectory_data_n_points, so the data
    # is sent in several chunks, some of them only for positioner 1.
    n_points = config["positioner"]["trajectory_data_n_points"] * 2 + 1
    alpha = [(1.0 + ii * 0.1, 0.1 + ii * 0.05) for ii in range(n_points)]

    traj = Trajectory(
        vfps,
        {1: {"alpha": alpha, "beta": TRAJ_1["beta"]}, 2: TRAJ_2},
    )
    assert await traj.send(allow_retry=False) is True

    assert vpositioners[1]._trajectory_n_points == (n_points, 2)
    assert len(vpositioners[1]._trajectory_points) == n_points + 2
    assert len(vpositioners[2]._trajectory_points) == 4


async def test_send_new_trajectory_fails(vfps, vpositioners, no_stop, monkeypatch):
    override_reply(
        monkeypatch,
        vpositioners[1],
        CommandID.SEND_NEW_TRAJECTORY,
        ResponseCode.ALREADY_IN_MOTION,
    )

    traj = Trajectory(vfps, {1: TRAJ_1})

    with (
        pytest.warns(JaegerUserWarning, match="ALREADY_IN_MOTION"),
        pytest.raises(TrajectoryError, match="Failed sending SEND_NEW_TRAJECTORY"),
    ):
        await traj.send()

    assert traj.failed


async def test_send_data_timed_out(vfps, vpositioners, no_stop, monkeypatch, mocker):
    mocker.patch.object(SendTrajectoryData, "timeout", 0.1)
    override_reply(monkeypatch, vpositioners[2], CommandID.SEND_TRAJECTORY_DATA)

    traj = Trajectory(vfps, {1: TRAJ_1, 2: TRAJ_2})

    with pytest.raises(TrajectoryError, match="SEND_TRAJECTORY_DATA command timed out"):
        await traj.send(allow_retry=False)

    assert traj.failed
    assert traj.failed_positioners == {2: "TIMED_OUT"}


async def test_send_data_retry(vfps, vpositioners, no_stop, monkeypatch):
    counter = override_reply(
        monkeypatch,
        vpositioners[1],
        CommandID.SEND_TRAJECTORY_DATA,
        ResponseCode.VALUE_OUT_OF_RANGE,
        times=1,
    )

    traj = Trajectory(vfps, {1: TRAJ_1})

    with pytest.warns(JaegerUserWarning, match="VALUE_OUT_OF_RANGE"):
        assert await traj.send(allow_retry=True) is True

    assert counter["n"] == 1
    assert traj.failed is False

    # Two stops before the first try, two after the failure, and two more
    # before the retry.
    assert no_stop.call_count == 6

    # In the retry the positioner received the full trajectory.
    assert len(vpositioners[1]._trajectory_points) == 4


async def test_send_data_retry_fails(vfps, vpositioners, no_stop, monkeypatch):
    override_reply(
        monkeypatch,
        vpositioners[1],
        CommandID.SEND_TRAJECTORY_DATA,
        ResponseCode.VALUE_OUT_OF_RANGE,
    )

    traj = Trajectory(vfps, {1: TRAJ_1})

    with (
        pytest.warns(JaegerUserWarning, match="VALUE_OUT_OF_RANGE"),
        pytest.raises(TrajectoryError, match="SEND_TRAJECTORY_DATA command failed"),
    ):
        await traj.send(allow_retry=True)

    assert traj.failed
    assert traj.failed_positioners == {1: "VALUE_OUT_OF_RANGE"}


@pytest.mark.parametrize(
    "response_code,error",
    [
        (ResponseCode.INVALID_TRAJECTORY, r"Positioners \[1\] got an INVALID_TRAJ"),
        (ResponseCode.VALUE_OUT_OF_RANGE, "TRAJECTORY_DATA_END failed"),
    ],
    ids=["INVALID_TRAJECTORY", "VALUE_OUT_OF_RANGE"],
)
async def test_send_data_end_fails(
    vfps,
    vpositioners,
    no_stop,
    monkeypatch,
    response_code,
    error,
):
    override_reply(
        monkeypatch,
        vpositioners[1],
        CommandID.TRAJECTORY_DATA_END,
        response_code,
    )

    traj = Trajectory(vfps, {1: TRAJ_1, 2: TRAJ_2})

    with (
        pytest.warns(JaegerUserWarning, match=response_code.name),
        pytest.raises(TrajectoryError, match=error),
    ):
        await traj.send(allow_retry=False)

    assert traj.failed
    assert traj.failed_positioners == {1: response_code.name}


async def test_send_data_end_timed_out(
    vfps,
    vpositioners,
    no_stop,
    monkeypatch,
    mocker,
):
    mocker.patch.object(TrajectoryDataEnd, "timeout", 0.1)
    override_reply(monkeypatch, vpositioners[2], CommandID.TRAJECTORY_DATA_END)

    traj = Trajectory(vfps, {1: TRAJ_1, 2: TRAJ_2})

    with pytest.raises(TrajectoryError, match="TRAJECTORY_DATA_END timed out"):
        await traj.send(allow_retry=False)

    assert traj.failed
    assert traj.failed_positioners == {2: "TIMED_OUT"}


async def test_start(vfps, vpositioners):
    vfps.pollers.start()

    traj = Trajectory(vfps, {1: TRAJ_1, 2: TRAJ_2})
    await traj.send(allow_retry=False)

    assert await traj.start(use_sync_line=False) is True

    assert traj.failed is False
    assert traj.use_sync_line is False
    assert traj.start_time is not None and traj.end_time is not None

    assert vpositioners[1].position == pytest.approx((2.0, 3.0), abs=0.01)
    assert vpositioners[2].position == pytest.approx((5.0, 4.0), abs=0.01)
    assert vfps[2].position == pytest.approx((5.0, 4.0), abs=0.01)

    # Pollers are restarted.
    assert vfps.pollers.running


@pytest.mark.parametrize(
    "elapsed, move_time, delay",
    [
        (1.0, 30.0, 1.0),  # Regular checks during the move.
        (29.5, 30.0, 0.6),  # Right after the expected end.
        (30.1, 30.0, 0.25),  # The move takes longer than expected.
        (32.0, 30.0, 0.25),
    ],
)
def test_get_poll_delay(elapsed, move_time, delay):
    assert get_poll_delay(elapsed, move_time) == pytest.approx(delay)


async def test_start_poll_delays(vfps, vpositioners, monkeypatch):
    vpositioner = vpositioners[1]
    destination = (2.0, 3.0)

    # The positioner stops when the test tells it to.
    def start_trajectory():
        vpositioner.status &= ~PositionerStatus.DISPLACEMENT_COMPLETED

    monkeypatch.setattr(vpositioner, "start_trajectory", start_trajectory)

    traj = Trajectory(vfps, {1: TRAJ_1})
    await traj.send(allow_retry=False)
    traj.move_time = 2.5

    # Use a fake clock that advances only when the trajectory sleeps.
    clock = {"now": 1000.0}
    delays: list[float] = []

    async def sleep(delay):
        delays.append(delay)
        clock["now"] += delay
        if clock["now"] >= 1002.8:
            vpositioner.position = destination
            vpositioner._set_displacement_completed()

    monkeypatch.setattr(
        trajectory_module,
        "asyncio",
        SimpleNamespace(sleep=sleep, create_task=asyncio.create_task),
    )
    monkeypatch.setattr(
        trajectory_module,
        "time",
        SimpleNamespace(time=lambda: clock["now"]),
    )

    assert await traj.start(use_sync_line=False)

    # Checks at 1, 2, 2.6 (just after the expected end), and 2.85 seconds.
    assert delays == pytest.approx([1.0, 1.0, 0.6, 0.25])


async def test_start_first_poll(vfps, vpositioners, mocker):
    traj = Trajectory(vfps, {1: TRAJ_1})
    await traj.send(allow_retry=False)
    assert traj.move_time is not None and traj.move_time < 1

    sleep = mocker.spy(trajectory_module.asyncio, "sleep")
    await traj.start(use_sync_line=False)

    # The first check is not earlier for short trajectories.
    assert sleep.call_args_list[0].args == (1.0,)


async def test_start_not_sent(vfps):
    traj = Trajectory(vfps, {1: TRAJ_1})

    with pytest.raises(TrajectoryError, match="has not been sent"):
        await traj.start()

    # Raising a TrajectoryError marks the trajectory as failed.
    assert traj.failed
    traj.failed = False

    traj._ready_to_start = True
    with pytest.raises(TrajectoryError, match="move_time not set"):
        await traj.start()


async def test_start_no_ieb(vfps, monkeypatch):
    monkeypatch.setattr(vfps, "ieb", None)

    traj = Trajectory(vfps, {1: TRAJ_1})
    traj._ready_to_start = True
    traj.move_time = 1.0

    with pytest.raises(TrajectoryError, match="IEB is not connected"):
        await traj.start(use_sync_line=True)


async def test_start_sync_line_closed(vfps):
    sync = vfps.ieb.get_device("sync")
    await sync.close()

    traj = Trajectory(vfps, {1: TRAJ_1})
    traj._ready_to_start = True
    traj.move_time = 1.0

    with pytest.raises(TrajectoryError, match="The SYNC line is on high"):
        await traj.start(use_sync_line=True)


async def test_start_sync_line(vfps, vpositioners, monkeypatch):
    sync = vfps.ieb.get_device("sync")
    sync_close = sync.close

    # The virtual positioners are not connected to the SYNC line, so we start
    # the trajectories when the line is closed.
    async def close():
        await sync_close()
        for vpositioner in vpositioners.values():
            vpositioner.start_trajectory()

    monkeypatch.setattr(sync, "close", close)

    traj = Trajectory(vfps, {1: TRAJ_1})
    await traj.send(allow_retry=False)

    assert await traj.start(use_sync_line=True)

    assert traj.use_sync_line is True
    assert vpositioners[1].position == pytest.approx((2.0, 3.0), abs=0.01)

    # The SYNC line is closed and then reopened after 0.5 seconds.
    assert (await sync.read())[0] == "closed"
    await asyncio.sleep(0.6)
    assert (await sync.read())[0] == "open"


async def test_start_trajectory_fails(vfps, vpositioners, monkeypatch, mocker):
    override_reply(
        monkeypatch,
        vpositioners[3],
        CommandID.START_TRAJECTORY,
        ResponseCode.INVALID_TRAJECTORY,
    )

    traj = Trajectory(vfps, {1: TRAJ_1})
    await traj.send(allow_retry=False)

    stop_trajectory = mocker.spy(vfps, "stop_trajectory")

    with (
        pytest.warns(JaegerUserWarning, match="INVALID_TRAJECTORY"),
        pytest.raises(TrajectoryError, match="START_TRAJECTORY failed"),
    ):
        await traj.start(use_sync_line=False)

    assert traj.failed
    stop_trajectory.assert_called_once()


async def test_start_locked_during_trajectory(vfps, vpositioners, mocker):
    traj = Trajectory(vfps, {1: TRAJ_1})
    await traj.send(allow_retry=False)

    # START_TRAJECTORY is a safe command so it is sent, but the trajectory
    # detects the FPS is locked as soon as it starts.
    vfps._locked = True

    stop_trajectory = mocker.spy(vfps, "stop_trajectory")

    with pytest.raises(TrajectoryError, match="FPS got locked during the trajectory"):
        await traj.start(use_sync_line=False)

    assert traj.failed
    assert traj.end_time is not None
    stop_trajectory.assert_called()


async def test_send_trajectory_locked_dumps_positions(vfps, vpositioners, monkeypatch):
    vpositioner = vpositioners[1]

    # The positioner collides and stops halfway.
    def start_trajectory():
        vpositioner.position = (1.5, 2.0)
        vfps._locked = True

    monkeypatch.setattr(vpositioner, "start_trajectory", start_trajectory)

    command = MagicMock()

    with pytest.raises(TrajectoryError, match="FPS got locked") as err:
        await send_trajectory(
            vfps,
            {1: TRAJ_1},
            use_sync_line=False,
            save_snapshot=False,
            command=command,
        )

    # The dump file has the positions at which the positioners stopped.
    traj = err.value.trajectory
    assert traj is not None and traj.dump_file is not None
    data = json.loads(traj.dump_file.read_text())
    assert data["success"] is False
    assert data["initial_positions"]["1"] == pytest.approx((0.0, 0.0), abs=0.01)
    assert data["final_positions"]["1"] == pytest.approx((1.5, 2.0), abs=0.01)
    command.debug.assert_any_call(trajectory_dump_file=str(traj.dump_file))


async def test_start_locked_update_position_fails(vfps, vpositioners, mocker):
    traj = Trajectory(vfps, {1: TRAJ_1})
    await traj.send(allow_retry=False)

    vfps._locked = True
    mocker.patch.object(vfps, "update_position", side_effect=JaegerError("No CAN"))

    # The original error is not replaced.
    with pytest.raises(TrajectoryError, match="FPS got locked during the trajectory"):
        await traj.start(use_sync_line=False)

    assert traj.failed


class _FastTime:
    """Replaces the time module so that each call advances 10 seconds."""

    def __init__(self):
        self._offset = 0.0

    def time(self):
        self._offset += 10
        return time.time() + self._offset


async def test_start_does_not_complete(vfps, vpositioners, monkeypatch):
    vpositioner = vpositioners[1]

    # The positioner starts moving but never completes the move.
    def start_trajectory():
        vpositioner.status &= ~PositionerStatus.DISPLACEMENT_COMPLETED
        vpositioner._trajectory_task = asyncio.create_task(asyncio.sleep(1000))

    monkeypatch.setattr(vpositioner, "start_trajectory", start_trajectory)

    traj = Trajectory(vfps, {1: TRAJ_1})
    await traj.send(allow_retry=False)

    monkeypatch.setattr(trajectory_module, "time", _FastTime())

    with pytest.raises(TrajectoryError, match="did not complete the move"):
        await traj.start(use_sync_line=False)

    assert traj.failed

    # The trajectory was stopped.
    assert vpositioner._trajectory_task is None


async def test_start_does_not_reach(vfps, vpositioners, monkeypatch):
    vpositioner = vpositioners[1]
    move_trajectory = vpositioner._move_trajectory

    # The positioner stops one degree short of its destination.
    async def _move_trajectory(move_time, end_position):
        end_position = (end_position[0] - 1, end_position[1])
        await move_trajectory(move_time, end_position)

    monkeypatch.setattr(vpositioner, "_move_trajectory", _move_trajectory)

    traj = Trajectory(vfps, {1: TRAJ_1, 2: TRAJ_2})
    await traj.send(allow_retry=False)

    with (
        pytest.warns(JaegerUserWarning, match="Positioner 1 may not have reached"),
        pytest.raises(TrajectoryError, match="did not reach their destinations"),
    ):
        await traj.start(use_sync_line=False)

    assert traj.failed
    assert vfps[1].position == pytest.approx((1.0, 3.0), abs=0.01)


async def test_abort_trajectory(vfps, vpositioners, monkeypatch, no_stop):
    traj = Trajectory(vfps, {1: TRAJ_1})
    await traj.send(allow_retry=False)

    await traj.abort_trajectory()
    assert vpositioners[1]._trajectory_points == []

    override_reply(
        monkeypatch,
        vpositioners[1],
        CommandID.SEND_TRAJECTORY_ABORT,
        ResponseCode.INVALID_COMMAND,
    )

    with (
        pytest.warns(JaegerUserWarning, match="INVALID_COMMAND"),
        pytest.raises(TrajectoryError, match="Cannot abort trajectory"),
    ):
        await traj.abort_trajectory()


async def test_send_trajectory_function(vfps, vpositioners, monkeypatch):
    monkeypatch.setitem(config["fps"], "use_sync_line", False)

    save_snapshot = AsyncMock()
    monkeypatch.setattr(vfps, "save_snapshot", save_snapshot)

    command = MagicMock()

    traj = await send_trajectory(
        vfps,
        {1: TRAJ_1},
        command=command,
        extra_dump_data={"key": "value"},
    )

    assert vpositioners[1].position == pytest.approx((2.0, 3.0), abs=0.01)

    # Snapshot is scheduled as a task.
    await asyncio.sleep(0)
    save_snapshot.assert_called_once()

    assert traj.dump_file is not None and traj.dump_file.exists()
    data = json.loads(traj.dump_file.read_text())
    assert data["success"] is True
    assert data["use_sync_line"] is False
    assert data["extra"] == {"key": "value"}

    command.info.assert_any_call(move_time=0.9)
    command.info.assert_any_call(folded=False)
    command.info.assert_any_call("All positioners have reached their destinations.")
    command.debug.assert_any_call(trajectory_dump_file=str(traj.dump_file))


async def test_send_trajectory_dumps_before_start(vfps, monkeypatch):
    dumps = []
    command = MagicMock()
    start = Trajectory.start

    async def read_and_start(self, **kwargs):
        dumps.append(json.loads(self.dump_file.read_text()))
        # The other keyword is only output when the trajectory ends.
        keywords = [call.kwargs for call in command.mock_calls if call.kwargs]
        path = str(self.dump_file)
        assert keywords == [{"trajectory_file": path}, {"move_time": 0.9}]
        return await start(self, **kwargs)

    monkeypatch.setattr(Trajectory, "start", read_and_start)

    traj = await send_trajectory(
        vfps,
        {1: TRAJ_1},
        use_sync_line=False,
        save_snapshot=False,
        command=command,
    )

    assert traj.dump_file is not None
    dumps.append(json.loads(traj.dump_file.read_text()))
    before, after = dumps

    assert before["trajectory"] == after["trajectory"]
    assert before["trajectory_send_time"] is not None
    assert before["success"] is False
    assert before["trajectory_start_time"] is None
    assert before["end_time"] is None
    assert before["final_positions"] == {}

    assert after["success"] is True
    assert after["end_time"] > after["trajectory_start_time"]
    assert after["final_positions"]["1"] == pytest.approx((2.0, 3.0), abs=0.01)

    command.debug.assert_called_with(trajectory_dump_file=str(traj.dump_file))
    assert list(traj.dump_file.parent.glob("*.tmp")) == []


async def test_send_trajectory_dump_before_start_fails(vfps, vpositioners, mocker):
    dump = mocker.patch.object(
        trajectory_module,
        "dump_trajectory",
        side_effect=[OSError("No space left"), None],
    )
    command = MagicMock()

    # The trajectory is executed anyway.
    await send_trajectory(
        vfps,
        {1: TRAJ_1},
        use_sync_line=False,
        save_snapshot=False,
        command=command,
    )

    assert dump.call_count == 2
    assert not any("trajectory_file" in call.kwargs for call in command.mock_calls)
    assert vpositioners[1].position == pytest.approx((2.0, 3.0), abs=0.01)


async def test_send_trajectory_no_dump(vfps):
    command = MagicMock()
    await send_trajectory(
        vfps,
        {1: TRAJ_1},
        use_sync_line=False,
        save_snapshot=False,
        dump=False,
        command=command,
    )

    keywords = {key for call in command.mock_calls for key in call.kwargs}
    assert not keywords & {"trajectory_file", "trajectory_dump_file"}


async def test_send_trajectory_no_send(vfps, vpositioners):
    traj = await send_trajectory(
        vfps,
        {1: TRAJ_1},
        use_sync_line=False,
        send_trajectory=False,
    )

    assert vpositioners[1]._trajectory_n_points == (0, 0)
    assert traj.dump_file is not None and traj.dump_file.exists()


async def test_send_trajectory_no_start(vfps, vpositioners):
    traj = await send_trajectory(
        vfps,
        {1: TRAJ_1},
        use_sync_line=False,
        start_trajectory=False,
        dump=False,
    )

    assert traj.dump_file is None
    assert traj.start_time is None
    assert vpositioners[1]._trajectory_n_points == (2, 2)
    assert vpositioners[1].position == (0.0, 0.0)


async def test_send_trajectory_no_ieb(vfps, monkeypatch):
    monkeypatch.setattr(vfps, "ieb", None)

    with pytest.raises(TrajectoryError, match="IEB is not connected"):
        await send_trajectory(vfps, {1: TRAJ_1}, use_sync_line=True)


async def test_send_trajectory_sync_line_closed(vfps):
    await vfps.ieb.get_device("sync").close()

    with pytest.raises(TrajectoryError, match="The SYNC line is on high"):
        await send_trajectory(vfps, {1: TRAJ_1}, use_sync_line=True)


async def test_send_trajectory_send_fails(vfps, vpositioners, monkeypatch):
    override_reply(
        monkeypatch,
        vpositioners[1],
        CommandID.SEND_TRAJECTORY_DATA,
        ResponseCode.VALUE_OUT_OF_RANGE,
    )

    with (
        pytest.warns(JaegerUserWarning),
        pytest.raises(TrajectoryError) as err,
    ):
        await send_trajectory(vfps, {1: TRAJ_1}, use_sync_line=False)

    assert "Something went wrong sending the trajectory" in str(err.value)
    assert isinstance(err.value.trajectory, Trajectory)

    # The trajectory is dumped even if it fails.
    dump_file = err.value.trajectory.dump_file
    assert dump_file is not None
    assert json.loads(dump_file.read_text())["success"] is False


async def test_send_trajectory_start_fails(vfps, vpositioners, monkeypatch):
    vpositioner = vpositioners[1]
    move_trajectory = vpositioner._move_trajectory

    async def _move_trajectory(move_time, end_position):
        await move_trajectory(move_time, (0.0, 0.0))

    monkeypatch.setattr(vpositioner, "_move_trajectory", _move_trajectory)

    with (
        pytest.warns(JaegerUserWarning),
        pytest.raises(TrajectoryError) as err,
    ):
        await send_trajectory(
            vfps,
            {1: TRAJ_1},
            use_sync_line=False,
            save_snapshot=False,
        )

    message = str(err.value)
    assert "Something went wrong during the trajectory" in message
    assert "seconds after start" in message

    trajectory = err.value.trajectory
    assert trajectory is not None and trajectory.dump_file is not None
    assert json.loads(trajectory.dump_file.read_text())["success"] is False


def test_send_new_trajectory_command():
    cmd = SendNewTrajectory(1, n_alpha=3, n_beta=4)
    data = cmd.data[1][0]
    assert bytes_to_int(data[0:4]) == 3
    assert bytes_to_int(data[4:8]) == 4

    cmd = SendNewTrajectory(1, data=SendNewTrajectory.get_data(1, 2))
    assert bytes_to_int(cmd.data[1][0][4:8]) == 2

    with pytest.raises(AssertionError):
        SendNewTrajectory(1)

    with pytest.raises(AssertionError):
        SendNewTrajectory.get_data(0, 2)


def test_send_trajectory_data_command():
    cmd = SendTrajectoryData(1, positions=[(90.0, 1.0), (180.0, 2.0)])
    data = cmd.data[1]

    assert len(data) == 2
    assert bytes_to_int(data[0][0:4], "i4") == int(MOTOR_STEPS / 4)
    assert bytes_to_int(data[0][4:8], "i4") == int(1.0 / TIME_STEP)
    assert bytes_to_int(data[1][0:4], "i4") == int(MOTOR_STEPS / 2)

    with pytest.raises(AssertionError):
        SendTrajectoryData(1)
