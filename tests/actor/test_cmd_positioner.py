#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_cmd_positioner.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
import json

import pytest
import yaml

from jaeger.commands import SetCurrent
from jaeger.exceptions import JaegerError, TrajectoryError
from jaeger.maskbits import PositionerStatus


pytestmark = [pytest.mark.usefixtures("vpositioners"), pytest.mark.asyncio]


async def invoke(actor, command_str: str, timeout: float = 20):
    """Invokes a command and waits for it to finish, with a timeout."""

    return await asyncio.wait_for(actor.invoke_mock_command(command_str), timeout)


def get_errors(actor) -> list[str]:
    """Returns the error keywords output by the actor."""

    return [reply["error"] for reply in actor.mock_replies if "error" in reply]


@pytest.fixture(autouse=True)
def setup_positioner_tests(vfps, mocker, fast_sleep):
    """Avoids saving snapshots and waiting in the positioner commands."""

    mocker.patch.object(vfps, "save_snapshot", return_value="snapshot.pdf")
    fast_sleep("jaeger.actor.commands.positioner")


@pytest.fixture()
async def folded(vfps, vpositioners):
    """Moves the virtual positioners to the folded position."""

    for vpositioner in vpositioners.values():
        vpositioner.position = (10.0, 170.0)

    await vfps.update_position()


@pytest.fixture()
def moving(vfps, mocker):
    """Makes the FPS report that it is moving."""

    mocker.patch.object(
        type(vfps),
        "moving",
        new_callable=mocker.PropertyMock,
        return_value=True,
    )


def can_commands(spy) -> list[str]:
    """Returns the names of the CAN commands sent, ignoring status polling."""

    return [str(call.args[0]) for call in spy.mock_calls if call.args]


@pytest.fixture()
def no_sync_line(mocker):
    """Starts trajectories without the SYNC line.

    The ``trajectory`` command always uses the SYNC line, which the virtual
    positioners do not listen to.

    """

    from jaeger.commands import Trajectory

    start = Trajectory.start

    async def start_no_sync(self, use_sync_line: bool = True):
        return await start(self, use_sync_line=False)

    return mocker.patch.object(Trajectory, "start", start_no_sync)


@pytest.fixture()
def trajectory_yaml(tmp_path):
    """Writes a trajectory YAML file."""

    path = tmp_path / "trajectory.yaml"
    path.write_text(
        yaml.dump(
            {
                1: {
                    "alpha": [[10.0, 0.1], [12.0, 0.5]],
                    "beta": [[170.0, 0.1], [172.0, 0.5]],
                }
            }
        )
    )

    return path


@pytest.fixture()
def trajectory_file(tmp_path):
    """Writes a trajectory file."""

    path = tmp_path / "trajectory.json"
    path.write_text(
        json.dumps(
            {
                "trajectory": {
                    "1": {
                        "alpha": [[10.0, 0.1], [12.0, 0.5]],
                        "beta": [[170.0, 0.1], [172.0, 0.5]],
                    }
                }
            }
        )
    )

    return path


# goto


async def test_goto_cowboy(actor, vpositioners):
    command = await invoke(actor, "goto --go-cowboy 1 2 10 20")
    assert command.status.did_succeed

    for pid in [1, 2]:
        assert vpositioners[pid].position == pytest.approx((10, 20), abs=0.01)
        assert actor.fps[pid].position == pytest.approx((10, 20), abs=0.01)

    assert vpositioners[3].position == pytest.approx((0, 0))


async def test_goto_cowboy_relative(actor, vpositioners, folded):
    command = await invoke(actor, "goto --go-cowboy --relative 1 -5 5")
    assert command.status.did_succeed

    assert vpositioners[1].position == pytest.approx((5, 175), abs=0.01)


async def test_goto_kaiju(actor, mocker):
    # The kaiju grid uses the wok calibrations, which include robots that are
    # not in the virtual FPS, so we only test that goto is called correctly.
    goto_ = mocker.patch("jaeger.actor.commands.positioner.goto_")

    command = await invoke(actor, "goto -s 1000 1 2 12 172")
    assert command.status.did_succeed

    goto_.assert_awaited_once()
    assert goto_.call_args.args[1] == {1: (12.0, 172.0), 2: (12.0, 172.0)}
    assert goto_.call_args.kwargs["go_cowboy"] is False
    assert goto_.call_args.kwargs["speed"] == 1000


async def test_goto_all(actor, vpositioners):
    command = await invoke(actor, "goto --go-cowboy --all --force 10 20")
    assert command.status.did_succeed

    for vpositioner in vpositioners.values():
        assert vpositioner.position == pytest.approx((10, 20), abs=0.01)


async def test_goto_all_no_force(actor, vpositioners):
    command = await invoke(actor, "goto --go-cowboy --all 10 20")
    assert command.status.did_fail

    assert "--force" in get_errors(actor)[0]
    assert vpositioners[1].position == pytest.approx((0, 0))


async def test_goto_no_angles(actor):
    command = await invoke(actor, "goto 1")
    assert command.status.did_fail

    assert "alpha and beta" in get_errors(actor)[0]


async def test_goto_negative_absolute(actor):
    command = await invoke(actor, "goto --go-cowboy 1 -5 20")
    assert command.status.did_fail

    assert "Negative angles" in get_errors(actor)[0]


async def test_goto_locked(actor, vpositioners):
    actor.fps._locked = True

    command = await invoke(actor, "goto --go-cowboy 1 10 20")
    assert command.status.did_fail

    assert "locked" in get_errors(actor)[0]
    assert vpositioners[1].position == pytest.approx((0, 0))


async def test_goto_moving(actor, moving):

    command = await invoke(actor, "goto --go-cowboy 1 10 20")
    assert command.status.did_fail

    assert "moving" in get_errors(actor)[0]


async def test_goto_unknown_positioner(actor):
    command = await invoke(actor, "goto --go-cowboy 1 100 10 20")
    assert command.status.did_fail

    assert "not connected" in get_errors(actor)[0]


async def test_goto_not_initialised(actor):
    actor.fps[1].status = PositionerStatus.UNKNOWN

    command = await invoke(actor, "goto --go-cowboy 1 10 20")
    assert command.status.did_fail

    assert "not initialised" in get_errors(actor)[0]


async def test_goto_disabled(actor, vpositioners, mocker):
    actor.fps[1].disabled = True

    # Disabled positioners do not reply, so updating the position times out.
    mocker.patch.object(actor.fps, "update_position")

    command = await invoke(actor, "goto --go-cowboy 1 10 20")
    assert command.status.did_fail

    assert "Goto command failed" in get_errors(actor)[0]
    assert vpositioners[1].position == pytest.approx((0, 0))


async def test_goto_fails(actor, mocker):
    mocker.patch(
        "jaeger.actor.commands.positioner.goto_",
        side_effect=TrajectoryError("trajectory failed"),
    )

    command = await invoke(actor, "goto 1 10 20")
    assert command.status.did_fail

    assert "trajectory failed" in get_errors(actor)[0]


async def test_goto_from_file_kaiju(actor, mocker, trajectory_file):
    goto_ = mocker.patch("jaeger.actor.commands.positioner.goto_")

    command = await invoke(actor, f"goto --from-file {trajectory_file}")
    assert command.status.did_succeed

    # Only the last point of the trajectory is used.
    goto_.assert_awaited_once()
    assert goto_.call_args.args[1] == {1: (12.0, 172.0)}


@pytest.mark.xfail(
    reason="commands/trajectory.py: Trajectory does not convert the positioner IDs "
    "loaded from a JSON file (always strings) to int, so sending fails with "
    "KeyError in fps.positioners[pos_id].",
    strict=True,
)
async def test_goto_from_file_cowboy(actor, vpositioners, folded, trajectory_file):
    command = await invoke(actor, f"goto --go-cowboy --from-file {trajectory_file}")
    assert command.status.did_succeed

    assert vpositioners[1].position == pytest.approx((12, 172), abs=0.01)


async def test_goto_from_file_cowboy_fails(actor, mocker, trajectory_file):
    mocker.patch(
        "jaeger.actor.commands.positioner.send_trajectory",
        side_effect=TrajectoryError("trajectory failed"),
    )

    command = await invoke(actor, f"goto --go-cowboy --from-file {trajectory_file}")
    assert command.status.did_fail

    assert "trajectory failed" in get_errors(actor)[0]


# speed


async def test_speed(actor, mocker):
    set_speed = mocker.spy(actor.fps[1], "set_speed")

    command = await invoke(actor, "speed 1 1000 1500")
    assert command.status.did_succeed

    set_speed.assert_called_once_with(1000, 1500)


async def test_speed_all(actor, mocker):
    spies = [mocker.spy(positioner, "set_speed") for positioner in actor.fps.values()]

    command = await invoke(actor, "speed --all 1000 1000")
    assert command.status.did_succeed

    assert all(spy.call_count == 1 for spy in spies)


async def test_speed_not_initialised(actor):
    actor.fps[1].status = PositionerStatus.UNKNOWN

    command = await invoke(actor, "speed 1 1000 1000")
    assert command.status.did_fail


async def test_speed_moving(actor, moving):

    command = await invoke(actor, "speed 1 1000 1000")
    assert command.status.did_fail

    assert "moving" in get_errors(actor)[0]


async def test_speed_fails(actor, mocker):
    mocker.patch.object(actor.fps[1], "set_speed", return_value=False)

    command = await invoke(actor, "speed 1 1000 1000")
    assert command.status.did_fail


# initialise


@pytest.mark.xfail(
    reason="positioner.py initialise(): calls Positioner.initialise("
    "initialise_datums=...) but Positioner.initialise() does not accept that "
    "argument, so the command always fails with TypeError.",
    strict=True,
)
@pytest.mark.parametrize("datums", [False, True])
async def test_initialise(actor, mocker, datums):
    initialise = mocker.spy(actor.fps[1], "initialise")

    command = await invoke(actor, "initialise 1" + (" --datums" if datums else ""))
    assert command.status.did_succeed

    initialise.assert_called_once_with(initialise_datums=datums)


async def test_initialise_unknown_positioner(actor):
    command = await invoke(actor, "initialise 100")
    assert command.status.did_fail

    assert "not connected" in get_errors(actor)[0]


async def test_initialise_fails(actor, mocker):
    mocker.patch.object(actor.fps[1], "initialise", return_value=False)

    command = await invoke(actor, "initialise 1")
    assert command.status.did_fail


# status


async def test_status_positioners(actor, vpositioners):
    vpositioners[2].position = (15.0, 25.0)

    command = await invoke(actor, "status 1 2")
    assert command.status.did_succeed

    status = [
        r["positioner_status"] for r in actor.mock_replies if "positioner_status" in r
    ]
    assert len(status) == 2
    assert status[1].split(",")[:3] == ["2", "15.0", "25.0"]

    # The general FPS keywords are only output when no positioners are passed.
    assert not any("locked" in reply for reply in actor.mock_replies)


async def test_status_quiet(actor):
    command = await invoke(actor, "status --quiet")
    assert command.status.did_succeed

    assert not any("positioner_status" in reply for reply in actor.mock_replies)
    assert any("locked" in reply for reply in actor.mock_replies)
    assert any("n_positioners" in reply for reply in actor.mock_replies)


async def test_status_unknown_position(actor, mocker):
    await actor.fps.pollers.stop()
    mocker.patch.object(actor.fps, "update_position")
    actor.fps[1].alpha = None
    actor.fps[1].beta = None

    command = await invoke(actor, "status 1")
    assert command.status.did_succeed

    status = [
        r["positioner_status"] for r in actor.mock_replies if "positioner_status" in r
    ]
    assert status[0].split(",")[:3] == ["1", "-999", "-999"]


async def test_status_unknown_positioner(actor):
    command = await invoke(actor, "status 100")
    assert command.status.did_fail


async def test_status_fails(actor, mocker):
    mocker.patch.object(actor.fps, "update_position", side_effect=JaegerError("bad"))

    command = await invoke(actor, "status 1")
    assert command.status.did_fail

    assert "Failed reporting status" in get_errors(actor)[0]


# current


def set_current_calls(spy) -> list:
    """Returns the SetCurrent commands sent."""

    return [
        call.args[0]
        for call in spy.mock_calls
        if call.args and isinstance(call.args[0], SetCurrent)
    ]


async def test_current(actor, mocker):
    send_command = mocker.spy(actor.fps, "send_command")

    command = await invoke(actor, "current 1 2 50 60")
    assert command.status.did_succeed

    assert len(set_current_calls(send_command)) == 2
    assert "current changed" in actor.mock_replies[-1]["text"]


async def test_current_all(actor, mocker):
    actor.fps[5].status = PositionerStatus.UNKNOWN
    send_command = mocker.spy(actor.fps, "send_command")

    command = await invoke(actor, "current --all 50 60")
    assert command.status.did_succeed

    # Only the initialised positioners.
    pids = sorted(cmd.positioner_ids[0] for cmd in set_current_calls(send_command))
    assert pids == [1, 2, 3, 4]


async def test_current_no_positioners(actor):
    command = await invoke(actor, "current 50 60")
    assert command.status.did_fail

    assert "no positioners provided" in get_errors(actor)[0]


async def test_current_unknown_positioner(actor):
    command = await invoke(actor, "current 100 50 60")
    assert command.status.did_fail


async def test_current_moving(actor, moving):

    command = await invoke(actor, "current 1 50 60")
    assert command.status.did_fail

    assert "moving" in get_errors(actor)[0]


# stop and unlock


async def test_stop(actor, mocker):
    stop_trajectory = mocker.spy(actor.fps, "stop_trajectory")

    command = await invoke(actor, "stop")
    assert command.status.did_succeed

    stop_trajectory.assert_called_once()
    assert "Trajectory aborted" in actor.mock_replies[-1]["text"]


async def test_unlock(actor):
    actor.fps._locked = True

    command = await invoke(actor, "unlock")
    assert command.status.did_succeed

    assert actor.fps.locked is False
    assert any(reply.get("locked") == "F" for reply in actor.mock_replies)


async def test_unlock_returns_false(actor, mocker):
    mocker.patch.object(actor.fps, "unlock", return_value=False)

    command = await invoke(actor, "unlock")
    assert command.status.did_fail

    assert "failed to unlock" in get_errors(actor)[0]


async def test_unlock_collision(actor, vpositioners):
    actor.fps._locked = True
    vpositioners[1].status |= PositionerStatus.COLLISION_ALPHA

    # STOP_TRAJECTORY does not clear the collision flag in the virtual positioner.
    command = await invoke(actor, "unlock")
    assert command.status.did_fail

    assert actor.fps.locked is True


# trajectory


async def test_trajectory(actor, vpositioners, folded, no_sync_line, trajectory_yaml):
    command = await invoke(actor, f"trajectory {trajectory_yaml}")
    assert command.status.did_succeed

    assert vpositioners[1].position == pytest.approx((12, 172), abs=0.01)


@pytest.mark.xfail(
    reason="positioner.py trajectory(): move_time is output as a string "
    "(f'{trajectory.move_time:.2f}') but the schema defines it as a number, so "
    "the reply fails validation and move_time is never emitted.",
    strict=True,
)
async def test_trajectory_move_time(actor, folded, no_sync_line, trajectory_yaml):
    command = await invoke(actor, f"trajectory {trajectory_yaml}")
    assert command.status.did_succeed

    assert get_errors(actor) == []
    assert any("move_time" in reply for reply in actor.mock_replies)


@pytest.mark.xfail(
    reason="commands/trajectory.py: Trajectory does not convert the positioner IDs "
    "loaded from a JSON file (always strings) to int, so sending fails with "
    "KeyError in fps.positioners[pos_id].",
    strict=True,
)
async def test_trajectory_json(
    actor, vpositioners, folded, no_sync_line, trajectory_file
):
    command = await invoke(actor, f"trajectory {trajectory_file}")
    assert command.status.did_succeed

    assert vpositioners[1].position == pytest.approx((12, 172), abs=0.01)


async def test_trajectory_moving(actor, moving, trajectory_file):

    command = await invoke(actor, f"trajectory {trajectory_file}")
    assert command.status.did_fail

    assert "moving" in get_errors(actor)[0]


async def test_trajectory_locked(actor, trajectory_file):
    actor.fps._locked = True

    command = await invoke(actor, f"trajectory {trajectory_file}")
    assert command.status.did_fail

    assert "locked" in get_errors(actor)[0]


async def test_trajectory_bad_path(actor, tmp_path):
    command = await invoke(actor, f"trajectory {tmp_path / 'bad.json'}")
    assert command.status.did_fail


async def test_trajectory_out_of_range(actor, tmp_path):
    path = tmp_path / "trajectory.yaml"
    path.write_text(
        yaml.dump(
            {
                1: {
                    "alpha": [[1000.0, 0.1], [12.0, 0.5]],
                    "beta": [[170.0, 0.1], [172.0, 0.5]],
                }
            }
        )
    )

    command = await invoke(actor, f"trajectory {path}")
    assert command.status.did_fail

    assert "SEND_TRAJECTORY_DATA" in get_errors(actor)[-1]


@pytest.mark.parametrize("stage", ["send", "start"])
async def test_trajectory_failed(actor, mocker, trajectory_file, stage):
    from jaeger.commands import Trajectory

    async def mock_stage(self, *args, **kwargs):
        self.failed = True
        self.data_send_time = 0.1
        self.move_time = 1.0

    async def mock_noop(self, *args, **kwargs):
        self.data_send_time = 0.1
        self.move_time = 1.0

    mocker.patch.object(
        Trajectory, "send", mock_stage if stage == "send" else mock_noop
    )
    mocker.patch.object(Trajectory, "start", mock_stage)

    command = await invoke(actor, f"trajectory {trajectory_file}")
    assert command.status.did_fail

    assert f"failed {stage}ing trajectory" in get_errors(actor)[-1]


# hall and led


@pytest.mark.parametrize(
    "command_str,can_command",
    [
        ("hall on", "HALL_ON"),
        ("hall off", "HALL_OFF"),
        ("led on", "SWITCH_LED_ON"),
        ("led off", "SWITCH_LED_OFF"),
    ],
)
async def test_hall_led(actor, mocker, command_str, can_command):
    send_command = mocker.spy(actor.fps, "send_command")

    command = await invoke(actor, f"{command_str} 1 2")
    assert command.status.did_succeed

    send_command.assert_any_call(can_command, positioner_ids=(1, 2))


@pytest.mark.xfail(
    reason="positioner.py hall/led commands: with no positioner IDs click passes an "
    "empty tuple, not None, so the 'positioner_id is None' fallback to all the "
    "positioners never applies and the CAN command is sent to no positioners.",
    strict=True,
)
@pytest.mark.parametrize(
    "command_str,can_command",
    [
        ("hall on", "HALL_ON"),
        ("hall off", "HALL_OFF"),
        ("led on", "SWITCH_LED_ON"),
        ("led off", "SWITCH_LED_OFF"),
    ],
)
async def test_hall_led_all(actor, mocker, command_str, can_command):
    # Mock send_command to not wait for replies (with the bug the command is
    # sent to no positioners and times out).
    await actor.fps.pollers.stop()
    send_command = mocker.patch.object(
        actor.fps,
        "send_command",
        new_callable=mocker.AsyncMock,
    )

    command = await invoke(actor, command_str)
    assert command.status.did_succeed

    send_command.assert_awaited_once()
    assert send_command.call_args.args[0] == can_command
    assert sorted(send_command.call_args.kwargs["positioner_ids"]) == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("command_str", ["hall on", "hall off", "led on", "led off"])
async def test_hall_led_unknown_positioner(actor, mocker, command_str):
    send_command = mocker.spy(actor.fps, "send_command")

    command = await invoke(actor, f"{command_str} 100")
    assert command.status.did_fail

    assert not any(
        cmd in can_commands(send_command)
        for cmd in ["HALL_ON", "HALL_OFF", "SWITCH_LED_ON", "SWITCH_LED_OFF"]
    )


# reload


async def test_reload(actor, mocker):
    initialise = mocker.spy(actor.fps, "initialise")

    command = await invoke(actor, "reload")
    assert command.status.did_succeed

    initialise.assert_called_once()


async def test_reload_fails(actor, mocker):
    mocker.patch.object(actor.fps, "initialise", side_effect=JaegerError("bad init"))

    command = await invoke(actor, "reload")
    assert command.status.did_fail

    assert "bad init" in get_errors(actor)[0]


# set-collision-margin


@pytest.mark.parametrize(
    "command_str,positioner_ids",
    [("set-collision-margin 5", None), ("set-collision-margin -p 1,2 -5", [1, 2])],
)
async def test_set_collision_margin(actor, mocker, command_str, positioner_ids):
    send_command = mocker.spy(actor.fps, "send_command")

    command = await invoke(actor, command_str)
    assert command.status.did_succeed

    send_command.assert_any_call(
        "SET_INCREASE_COLLISION_MARGIN",
        positioner_ids=positioner_ids,
        margin=int(command_str.split()[-1]),
    )


async def test_set_collision_margin_fails(actor, mocker):
    await actor.fps.pollers.stop()

    margin_command = mocker.MagicMock()
    margin_command.status.failed = True
    mocker.patch.object(
        actor.fps,
        "send_command",
        new_callable=mocker.AsyncMock,
        return_value=margin_command,
    )

    command = await invoke(actor, "set-collision-margin 5")
    assert command.status.did_fail


async def test_set_collision_margin_out_of_range(actor):
    command = await invoke(actor, "set-collision-margin 50")
    assert command.status.did_fail
