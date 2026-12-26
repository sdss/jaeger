#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2018-10-08
# @Filename: trajectory.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import time
import warnings
from glob import glob

from typing import TYPE_CHECKING, Any, cast

import numpy

import drift
from sdsstools import read_yaml_file
from sdsstools.time import get_sjd

from jaeger import config, log
from jaeger.commands import Command, CommandID
from jaeger.commands.base import SuperMessage
from jaeger.exceptions import JaegerUserWarning, TrajectoryError
from jaeger.ieb import IEB
from jaeger.maskbits import FPSStatus, ResponseCode
from jaeger.utils import int_to_bytes


if TYPE_CHECKING:
    from clu.command import Command as CluCommand

    from jaeger import FPS
    from jaeger.actor import JaegerActor


__all__ = [
    "SendNewTrajectory",
    "SendTrajectoryAbort",
    "SendTrajectoryData",
    "StartTrajectory",
    "StopTrajectory",
    "Trajectory",
    "TrajectoryDataEnd",
    "send_trajectory",
]


MOTOR_STEPS = config["positioner"]["motor_steps"]
TIME_STEP = config["positioner"]["time_step"]


#: Interval, in seconds, between status checks while a trajectory is running, and after
#: the time at which it should have finished.
POLL_INTERVAL = 1.0
END_POLL_INTERVAL = 0.25

#: How long after the expected end of the trajectory to check if it has finished.
END_POLL_MARGIN = 0.1


TrajectoryDataType = dict[int, dict[str, list[tuple[float, float]]]]


async def send_trajectory(
    fps: FPS,
    trajectories: str | pathlib.Path | TrajectoryDataType,
    use_sync_line: bool | None = None,
    send_trajectory: bool = True,
    start_trajectory: bool = True,
    command: CluCommand[JaegerActor] | None = None,
    dump: bool | str = True,
    extra_dump_data: dict[str, Any] | None = None,
    save_snapshot: bool = True,
) -> Trajectory:
    """Sends a set of trajectories to the positioners.

    This is a low-level function that raises errors when a problem is
    encountered. Most users should use `.FPS.send_trajectory` instead.
    `.send_trajectory` automates `.Trajectory` by calling the different
    methods in order, but provides less control.

    Parameters
    ----------
    fps
        The instance of `.FPS` that will receive the trajectory.
    trajectories
        Either a path to a YAML file to read or a dictionary with the
        trajectories. In either case the format must be a dictionary in
        which the keys are the ``positioner_ids`` and each value is a
        dictionary containing two keys: ``alpha`` and ``beta``, each
        pointing to a list of tuples ``(position, time)``, where
        ``position`` is in degrees and ``time`` is in seconds.
    use_sync_line
        If `True`, the SYNC line will be used to synchronise the beginning of
        all trajectories. Otherwise a `.START_TRAJECTORY` command will be sent
        over the CAN network. If `None`, defaults to the configuration parameter.
    send_trajectory
        If `True`, sends the trajectory to the positioners and returns the
        `.Trajectory` instance.
    start_trajectory
        If `True`, runs the trajectory after sending it. Otherwise, returns
        the `.Trajectory` instance after sending the data. Ignored if
        `send_trajectory=False`.
    command
        A command to which to output informational messages.
    dump
        Whether to dump a JSON with the trajectory to disk. If `True`,
        the trajectory is stored in ``/data/logs/jaeger/trajectories/<MJD>`` with
        a unique sequence for each trajectory. A string can be passed with a
        custom path. The dump file is created after sending the trajectory, before
        it starts, and is overwritten with the final values when the trajectory
        completes or fails. Until then ``end_time`` is null.
    extra_dump_data
        A dictionary with additional parameters to add to the dump JSON.
    save_snapshot
        If `True`, a snapshot image is saved at the end of the trajectory.

    Raises
    ------
    TrajectoryError
        If encounters a problem sending the trajectory.
    FPSLockedError
        If the FPS is locked.

    Examples
    --------
    ::

        >>> fps = FPS()
        >>> await fps.initialise()

        # Send a trajectory with two points for positioner 4
        >>> await fps.send_trajectory({4: {'alpha': [(90, 0), (91, 3)],
                                           'beta': [(20, 0), (23, 4)]}})

    """

    if extra_dump_data is None:
        extra_dump_data = {}
    traj = Trajectory(fps, trajectories, extra_dump_data=extra_dump_data)

    if dump is False:
        traj.dump_file = None

    if use_sync_line is None:
        use_sync_line = config["fps"]["use_sync_line"]

    assert isinstance(use_sync_line, bool)

    if use_sync_line:
        if not isinstance(fps.ieb, IEB) or fps.ieb.disabled:
            raise TrajectoryError("IEB is not connected. Cannot use SYNC line.", traj)
        if (await fps.ieb.get_device("sync").read())[0] == "closed":
            raise TrajectoryError("The SYNC line is on high.", traj)

    if send_trajectory is False:
        dump_trajectory(traj, command=command)
        return traj

    msg = "Sending trajectory data."
    log.debug(msg)
    if command:
        command.debug(msg)

    try:
        await traj.send()
    except TrajectoryError as err:
        dump_trajectory(traj, command=command)
        raise TrajectoryError(
            f"Something went wrong sending the trajectory: {err}",
            err.trajectory,
        )

    msg = f"Trajectory sent in {traj.data_send_time:.1f} seconds."
    log.debug(msg)
    if command:
        command.debug(msg)

    if start_trajectory:
        # Save the paths while the positioners move. Not being able to do it is not a
        # reason to cancel the move.
        try:
            dump_trajectory(traj, finished=False)
        except Exception as err:
            log.error(f"Failed saving the trajectory before starting it: {err}")
        else:
            # This is not trajectory_dump_file, which means that the trajectory ended.
            if command and traj.dump_file:
                command.debug(trajectory_file=str(traj.dump_file.absolute()))

    log.info(f"Expected time to complete trajectory: {traj.move_time:.2f} seconds.")
    if command and traj.move_time:
        command.info(move_time=round(traj.move_time, 2))

    if start_trajectory is False:
        dump_trajectory(traj, command=command)
        return traj

    msg = "Starting trajectory ..."
    log.info(msg)
    if command:
        command.info(msg)

    try:
        await traj.start(use_sync_line=use_sync_line)
    except TrajectoryError as err:
        if traj.start_time is not None and traj.end_time is not None:
            elapsed = traj.end_time - traj.start_time
            elapsed_msg = f" Trajectory failed {elapsed:.2f} seconds after start."
        else:
            elapsed_msg = ""

        raise TrajectoryError(
            f"Something went wrong during the trajectory: {err}.{elapsed_msg}",
            err.trajectory,
        )
    finally:
        # Not explicitly updating the positions here because save_snapshot()
        # will do that and no need to waste extra time. Do not wait for this.
        if save_snapshot:
            asyncio.create_task(fps.save_snapshot())

        dump_trajectory(traj, command=command)

    if command:
        command.info(folded=(await fps.is_folded()))

    msg = "All positioners have reached their destinations."
    log.info(msg)
    if command:
        command.info(msg)

    return traj


def get_poll_delay(elapsed: float, move_time: float) -> float:
    """Returns how long to wait until the next status check during a trajectory.

    Parameters
    ----------
    elapsed
        The time since the trajectory started, in seconds.
    move_time
        The expected duration of the trajectory, in seconds.

    """

    remaining = move_time + END_POLL_MARGIN - elapsed

    if remaining <= 0:
        return END_POLL_INTERVAL

    # Check at least once per interval, and then right after the expected end.
    return min(POLL_INTERVAL, remaining)


def dump_trajectory(
    trajectory: Trajectory,
    path: pathlib.Path | str | None = None,
    command: CluCommand[JaegerActor] | None = None,
    finished: bool = True,
):
    """Dumps the trajectory to a JSON file, replacing it if it exists.

    Parameters
    ----------
    trajectory
        The trajectory to dump.
    path
        The path of the file. Defaults to the ``dump_file`` of the trajectory.
    command
        A command to which to output the path of the file.
    finished
        Whether the trajectory has completed or failed. If `False`, ``end_time`` and
        ``final_positions`` are not set.

    """

    if path is None:
        if trajectory.dump_file is None:
            return

        path = trajectory.dump_file

    path = pathlib.Path(path).absolute()

    trajectory.dump_data["success"] = finished and not trajectory.failed
    trajectory.dump_data["trajectory_start_time"] = trajectory.start_time
    trajectory.dump_data["trajectory_send_time"] = trajectory.data_send_time
    trajectory.dump_data["use_sync_line"] = trajectory.use_sync_line
    if finished:
        trajectory.dump_data["end_time"] = time.time()
        trajectory.dump_data["final_positions"] = trajectory.fps.get_positions_dict()
    trajectory.dump_data["failed_positioners"] = trajectory.failed_positioners

    path.parent.mkdir(parents=True, exist_ok=True)

    # Replace the file in one step, since it may be read at the same time.
    temporary = path.with_name(path.name + ".tmp")
    with open(temporary, "w") as f:
        f.write(json.dumps(trajectory.dump_data, indent=2))
    os.replace(temporary, path)

    if command:
        command.debug(trajectory_dump_file=str(path))


class Trajectory:
    """Prepares and sends a trajectory to the FPS.

    Most user will prefer using `.FPS.send_trajectory`, which automates the
    process. This class provides fine-grain control over the process.

    Parameters
    ----------
    fps
        The instance of `.FPS` that will receive the trajectory.
    trajectories
        Either a path to a YAML file to read or a dictionary with the
        trajectories. In either case the format must be a dictionary in
        which the keys are the ``positioner_ids`` and each value is a
        dictionary containing two keys: ``alpha`` and ``beta``, each
        pointing to a list of tuples ``(position, time)``, where
        ``position`` is in degrees and ``time`` is in seconds.
    extra_dump_data
        A dictionary with additional parameters to add to the dump JSON.

    Raises
    ------
    TrajectoryError
        If encounters a problem sending the trajectory.
    FPSLockedError
        If the FPS is locked.

    Examples
    --------
    Given the following two-point trajectory for positioner 4 ::

        points = {4: {'alpha': [(90, 0), (91, 3)],
                      'beta': [(20, 0), (23, 4)]}}

    the normal process to execute the trajectory is ::

        trajectory = Trajectory(fps, points)
        await trajectory.send()    # Sends the trajectory but does not yet execute it.
        await trajectory.start()   # This starts the trajectory (positioners move).

    """

    def __init__(
        self,
        fps: FPS,
        trajectories: str | pathlib.Path | TrajectoryDataType,
        extra_dump_data: dict[str, Any] | None = None,
    ):
        if extra_dump_data is None:
            extra_dump_data = {}
        self.fps = fps
        self.trajectories: TrajectoryDataType

        if isinstance(trajectories, (str, pathlib.Path)):
            path = pathlib.Path(trajectories)
            if path.suffix == ".json":
                with open(path, "r") as fd:
                    self.trajectories = json.loads(fd.read())["trajectory"]
            else:
                self.trajectories = cast(dict, read_yaml_file(trajectories))
        elif isinstance(trajectories, dict):
            self.trajectories = trajectories
        else:
            raise TrajectoryError("invalid trajectory data.", self)

        # Positioner IDs are strings when loaded from JSON. Convert them to int.
        try:
            pids = [int(pid) for pid in self.trajectories]
        except (TypeError, ValueError):
            raise TrajectoryError("Invalid positioner IDs in trajectory.", self)

        if len(set(pids)) != len(pids):
            raise TrajectoryError("Duplicate positioner trajectories.", self)
        self.trajectories = dict(zip(pids, self.trajectories.values()))

        # List of positioners that failed receiving the trajectory and reason.
        self.failed_positioners: dict[int, str] = {}

        self.validate()

        #: Number of points sent to each positioner as a tuple ``(alpha, beta)``.
        self.n_points = {}

        #: The time required to complete the trajectory.
        self.move_time: float | None = None

        #: How long it took to send the trajectory.
        self.data_send_time: float | None = None

        self.failed = False
        self.send_new_trajectory_failed = False

        # Commands that will be sent. Mostly for inspection if the trajectory fails.
        self.data_send_cmd: Command | None = None
        self.end_traj_cmds: Command | None = None

        self.start_time: float | None = None
        self.end_time: float | None = None

        self.use_sync_line: bool = True
        self._ready_to_start = False

        self.dump_data = {
            "start_time": time.time(),
            "success": False,
            "trajectory_send_time": None,
            "trajectory_start_time": None,
            "end_time": None,
            "use_sync_line": True,
            "extra": extra_dump_data,
            "trajectory": self.trajectories,
            "initial_positions": self.fps.get_positions_dict(),
            "final_positions": {},
        }

        # Generate default dump file path.
        dirname = config["positioner"]["trajectory_dump_path"]
        mjd = str(get_sjd())
        dirname = pathlib.Path(dirname) / mjd

        files = sorted(glob(os.path.join(dirname, "*.json")))
        if len(files) == 0:
            seq = 1
        else:
            seq = int(files[-1].split("-")[-1].split(".")[0]) + 1

        basename = f"trajectory-{mjd}-{seq:04d}.json"

        self.dump_file: pathlib.Path | None = dirname / basename

    def validate(self):
        """Validates the trajectory."""

        if len(self.trajectories) == 0:
            raise TrajectoryError("trajectory is empty.", self)

        for pid in self.trajectories:
            trajectory = self.trajectories[pid]

            if "alpha" not in trajectory or "beta" not in trajectory:
                self.failed_positioners[pid] = "NO_DATA"
                raise TrajectoryError(
                    f"Positioner {pid} missing alpha or beta data.",
                    self,
                )

            for arm in ["alpha", "beta"]:
                data = numpy.array(next(zip(*trajectory[arm])))

                if arm == "beta" and config.get("safe_mode", False):
                    if config["safe_mode"] is True:
                        min_beta = 160
                    else:
                        min_beta = config["safe_mode"]["min_beta"]
                    if numpy.any(data < min_beta):
                        self.failed_positioners[pid] = "SAFE_MODE"
                        raise TrajectoryError(
                            f"Positioner {pid}: safe mode is on and beta < {min_beta}.",
                            self,
                        )

    async def send(self, allow_retry: bool = True):
        """Sends the trajectory but does not start it."""

        if self.fps.locked:
            raise TrajectoryError(f"FPS is locked by {self.fps.locked_by}.", self)

        self.move_time = 0.0

        # If the positioners are idle there is no need to give them time to stop.
        idle = bool(self.fps.status & FPSStatus.IDLE)
        await self.fps.stop_trajectory(wait_for_replies=idle)
        await self.fps.stop_trajectory(clear_flags=True, wait_for_replies=idle)

        if not await self.fps.update_status(timeout=1.0):
            self.failed = True
            raise TrajectoryError("Some positioners did not respond.", self)

        if self.fps.moving:
            raise TrajectoryError("The FPS is moving. Cannot send trajectory.", self)

        # Check that all positioners are ready to receive a new trajectory.
        for pos_id in self.trajectories:
            positioner = self.fps.positioners[pos_id]
            status = positioner.status

            if positioner.disabled:
                raise TrajectoryError(
                    f"positioner_id={pos_id} is disabled/offline but was "
                    "included in the trajectory.",
                    self,
                )

            if (
                positioner.flags.DATUM_ALPHA_INITIALIZED not in status
                or positioner.flags.DATUM_BETA_INITIALIZED not in status
                or positioner.flags.DISPLACEMENT_COMPLETED not in status
            ):
                self.failed = True
                self.failed_positioners[pos_id] = "NOT_READY"
                raise TrajectoryError(
                    f"positioner_id={pos_id} is not ready to receive a trajectory.",
                    self,
                )

            traj_pos = self.trajectories[pos_id]

            self.n_points[pos_id] = (len(traj_pos["alpha"]), len(traj_pos["beta"]))

            # Gets maximum time for this positioner
            max_time_pos = max(
                [
                    max(list(zip(*traj_pos["alpha"]))[1]),
                    max(list(zip(*traj_pos["beta"]))[1]),
                ]
            )

            # Updates the global trajectory max time.
            self.move_time = max(self.move_time, max_time_pos)

        new_traj_data = {}
        for pos_id in self.trajectories:
            data = SendNewTrajectory.get_data(
                self.n_points[pos_id][0],
                self.n_points[pos_id][1],
            )
            new_traj_data[pos_id] = data

        # Starts trajectory
        new_traj_cmd = await self.fps.send_command(
            "SEND_NEW_TRAJECTORY",
            positioner_ids=list(self.trajectories),
            data=new_traj_data,
        )

        if new_traj_cmd.status.failed or new_traj_cmd.status.timed_out:
            self.failed = True
            raise TrajectoryError("Failed sending SEND_NEW_TRAJECTORY.", self)

        start_trajectory_send_time = time.time()

        # How many points from the trajectory are we putting in each command.
        n_chunk = config["positioner"]["trajectory_data_n_points"]

        # Gets the maximum number of points for each arm for all positioners.
        max_points = numpy.max(list(self.n_points.values()), axis=0)
        max_points = {"alpha": max_points[0], "beta": max_points[1]}

        # Send chunks of size n_chunk to all the positioners in parallel.
        # Do alpha first, then beta.
        for arm in ["alpha", "beta"]:
            for jj in range(0, max_points[arm], n_chunk):
                data = {}
                send_trajectory_pids = []

                for pos_id in self.trajectories:
                    arm_chunk = self.trajectories[pos_id][arm][jj : jj + n_chunk]
                    if len(arm_chunk) == 0:
                        continue

                    send_trajectory_pids.append(pos_id)

                    positions = numpy.array(arm_chunk).astype(numpy.float64)
                    data_pos = SendTrajectoryData.calculate_positions(positions)

                    data[pos_id] = data_pos

                self.data_send_cmd = await self.fps.send_command(
                    "SEND_TRAJECTORY_DATA",
                    positioner_ids=send_trajectory_pids,
                    data=data,
                )

                status = self.data_send_cmd.status
                replies = self.data_send_cmd.replies
                if status.failed or status.timed_out:
                    for reply in replies:
                        if reply.response_code != ResponseCode.COMMAND_ACCEPTED:
                            pid = reply.positioner_id
                            code = reply.response_code.name or "UNKNOWN_ERROR"
                            self.failed_positioners[pid] = code
                            log.warning(f"Positioner {pid} failed with code {code!r}.")

                    if status.timed_out:
                        sent_pid = set(send_trajectory_pids)
                        replied_pid = {reply.positioner_id for reply in replies}
                        not_responded = sent_pid - replied_pid
                        for pid in not_responded:
                            self.failed_positioners[pid] = "TIMED_OUT"
                            log.warning(f"Positioner {pid} timed out.")

                    if allow_retry:
                        log.warning("Failed sending trajectory data. Retrying once.")

                        # Stop trajectories and wait a few seconds before retrying.
                        await self.fps.stop_trajectory()
                        await self.fps.stop_trajectory(clear_flags=True)
                        await asyncio.sleep(5)

                        return await self.send(allow_retry=False)
                    else:
                        self.failed = True

                        error_type = "timed out" if status.timed_out else "failed"
                        raise TrajectoryError(
                            f"At least one SEND_TRAJECTORY_DATA command {error_type}.",
                            self,
                        )

        # Finalise the trajectories
        self.end_traj_cmds = await self.fps.send_command(
            "TRAJECTORY_DATA_END",
            positioner_ids=list(self.trajectories.keys()),
        )

        status = self.end_traj_cmds.status
        replies = self.end_traj_cmds.replies
        if status.failed or status.timed_out:
            invalid_pids: list[int] = []
            for reply in replies:
                if reply.response_code != ResponseCode.COMMAND_ACCEPTED:
                    pid = reply.positioner_id
                    code = reply.response_code.name or "UNKNOWN_ERROR"
                    self.failed_positioners[pid] = code
                    log.warning(f"Positioner {pid} failed with code {code!r}.")

                    if reply.response_code == ResponseCode.INVALID_TRAJECTORY:
                        invalid_pids.append(pid)

            if status.timed_out:
                replied_pid = {reply.positioner_id for reply in replies}
                for pid in set(self.trajectories) - replied_pid:
                    self.failed_positioners[pid] = "TIMED_OUT"
                    log.warning(f"Positioner {pid} timed out.")

            self.failed = True

            if len(invalid_pids) > 0:
                raise TrajectoryError(
                    f"Positioners {sorted(invalid_pids)} got an "
                    "INVALID_TRAJECTORY reply.",
                    self,
                )

            error_type = "timed out" if status.timed_out else "failed"
            raise TrajectoryError(f"TRAJECTORY_DATA_END {error_type}.", self)

        self.data_send_time = time.time() - start_trajectory_send_time

        self._ready_to_start = True
        self.failed = False

        return True

    async def start(self, use_sync_line: bool = True):
        """Starts the trajectory."""

        if not self._ready_to_start or self.failed:
            raise TrajectoryError("The trajectory has not been sent.", self)

        if self.move_time is None:
            raise TrajectoryError("move_time not set.", self)

        self.use_sync_line = use_sync_line

        if use_sync_line:
            if not isinstance(self.fps.ieb, IEB) or self.fps.ieb.disabled:
                raise TrajectoryError(
                    "IEB is not connected. Cannot use SYNC line.",
                    self,
                )
            if (await self.fps.ieb.get_device("sync").read())[0] == "closed":
                raise TrajectoryError("The SYNC line is on high.", self)

            sync = self.fps.ieb.get_device("sync")
            assert isinstance(sync, drift.Relay)

            # Set SYNC line to high.
            await sync.close()

            # Schedule reseting of SYNC line
            asyncio.get_event_loop().call_later(0.5, asyncio.create_task, sync.open())

        else:
            # Start trajectories
            n_expected = len([pos for pos in self.fps.values() if not pos.offline])
            start_traj_command = await self.fps.send_command(
                "START_TRAJECTORY",
                positioner_ids=0,
                timeout=1,
                # All positioners reply, including those not in the trajectory but not
                # offline ones.
                n_positioners=n_expected,
            )

            if start_traj_command.status.failed:
                await self.fps.stop_trajectory()
                self.failed = True
                raise TrajectoryError("START_TRAJECTORY failed", self)

        restart_pollers = bool(self.fps.pollers.running)
        await self.fps.pollers.stop()

        self.start_time = time.time()

        # Do not make the first check earlier, even if the trajectory is shorter, to be
        # sure that the positioners have had time to report that they are moving.
        poll_delay = POLL_INTERVAL

        try:
            while True:
                await asyncio.sleep(poll_delay)

                if self.fps.locked:
                    raise TrajectoryError(
                        "The FPS got locked during the trajectory.",
                        self,
                    )

                await self.fps.update_status()

                if self.fps.status & FPSStatus.IDLE:
                    self.failed = False
                    break

                elapsed = time.time() - self.start_time
                if elapsed > (self.move_time + 3):
                    raise TrajectoryError(
                        "Some positioners did not complete the move.",
                        self,
                    )

                poll_delay = get_poll_delay(elapsed, self.move_time)

            # TODO: There seems to be bug in the firmware. Sometimes when a positioner
            # fails to start its trajectory, at the end of the trajectory time it
            # does believe it has reached the commanded position, although it's still
            # at the initial position. In those cases issuing a SEND_TRAJECTORY_ABORT
            # followed by a position update seems to return correct positions.
            await self.fps.stop_trajectory()

            # The FPS says they have all stopped moving but check that they are
            # actually at their positions.
            await self.fps.update_position()
            failed_reach = False
            for pid in self.trajectories:
                alpha = self.trajectories[pid]["alpha"][-1][0]
                beta = self.trajectories[pid]["beta"][-1][0]
                current_position = numpy.array(self.fps[pid].position)
                if not numpy.allclose(current_position, [alpha, beta], atol=0.1):
                    warnings.warn(
                        f"Positioner {pid} may not have reached its destination.",
                        JaegerUserWarning,
                    )
                    failed_reach = True

            if failed_reach:
                raise TrajectoryError(
                    "Some positioners did not reach their destinations.",
                    self,
                )

        except BaseException as err:
            self.failed = True
            await self.fps.stop_trajectory()

            # Get the positions at which the positioners stopped, which are saved in the
            # dump file. Do not delay a cancellation, and do not hide the original error.
            if isinstance(err, Exception):
                try:
                    await self.fps.update_position()
                except Exception as update_err:
                    log.error(
                        "Failed updating the positions after a failed trajectory: "
                        f"{update_err}"
                    )

            raise

        finally:
            self.end_time = time.time()
            if restart_pollers:
                self.fps.pollers.start()

        return True

    def dump_trajectory(self, path: str | None = None):
        """Dumps the trajectory to a JSON file."""

        dump_trajectory(self, path=path)

    async def abort_trajectory(self):
        """Aborts the trajectory transmission."""

        cmd = await self.fps.send_command(
            "SEND_TRAJECTORY_ABORT",
            positioner_ids=list(self.trajectories.keys()),
        )

        if cmd.status.failed:
            raise TrajectoryError("Cannot abort trajectory transmission.", self)


class SendNewTrajectory(Command):
    """Starts a new trajectory and sends the number of points."""

    command_id = CommandID.SEND_NEW_TRAJECTORY
    broadcastable = False
    move_command = True

    def __init__(self, positioner_ids, n_alpha=None, n_beta=None, **kwargs):
        if n_alpha is not None and n_beta is not None:
            kwargs["data"] = self.get_data(n_alpha, n_beta)
        else:
            assert "data" in kwargs, "n_alpha/n_beta or data need to be passed."

        super().__init__(positioner_ids, **kwargs)

    @staticmethod
    def get_data(n_alpha, n_beta):
        """Returns the data bytearray from a pair for ``(n_alpha, n_beta)``."""

        alpha_positions = int(n_alpha)
        beta_positions = int(n_beta)

        assert alpha_positions > 0 and beta_positions > 0

        data = int_to_bytes(alpha_positions) + int_to_bytes(beta_positions)

        return data


class SendTrajectoryData(Command):
    """Sends a data point in the trajectory.

    This command sends multiple messages that represent a full trajectory.

    Parameters
    ----------
    positions : list
        A list of tuples in which the first element is the angle, in degrees,
        and the second is the associated time, in seconds.

    Examples
    --------
        >>> SendTrajectoryData([(90, 10), (88, 12), (80, 20)])

    """

    command_id = CommandID.SEND_TRAJECTORY_DATA
    broadcastable = False
    move_command = True  # Technically no, but it's move-adjacent.

    def __init__(self, positioner_ids, positions=None, **kwargs):
        if positions is not None:
            kwargs["data"] = self.calculate_positions(positions)
        else:
            assert "data" in kwargs, "positions or data need to be passed."

        super().__init__(positioner_ids, **kwargs)

    @staticmethod
    def calculate_positions(positions):
        """Converts angle-time posions to bytes data."""

        positions = numpy.array(positions).astype(numpy.float64)

        positions[:, 0] = positions[:, 0] / 360.0 * MOTOR_STEPS
        positions[:, 1] /= TIME_STEP

        positions = positions.astype(numpy.int32)

        data = []
        for angle, tt in positions:
            data.append(int_to_bytes(angle, dtype="i4") + int_to_bytes(tt, dtype="i4"))

        return data


class TrajectoryDataEnd(Command):
    """Indicates that the transmission for the trajectory has ended."""

    command_id = CommandID.TRAJECTORY_DATA_END
    broadcastable = False
    move_command = True


class SendTrajectoryAbort(Command):
    """Aborts sending a trajectory."""

    command_id = CommandID.SEND_TRAJECTORY_ABORT
    broadcastable = False
    move_command = False
    safe = True


class StartTrajectory(Command):
    """Starts the trajectories."""

    command_id = CommandID.START_TRAJECTORY
    broadcastable = True
    move_command = True
    safe = True


class StopTrajectory(Command):
    """Stop the trajectories."""

    command_id = CommandID.STOP_TRAJECTORY
    broadcastable = True
    safe = True

    def _generate_messages_internal(self):
        """Generates the messages without using the UID pool for broadcasts.

        Broadcasts always use UID 0, so only one can normally be running. A stop must
        always be sent, even if another one is still waiting for replies.

        """

        if self.is_broadcast:
            return [SuperMessage(self, positioner_id=0, uid=0, data=self.data[0][0])]

        return super()._generate_messages_internal()
