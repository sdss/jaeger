#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2019-11-12
# @Filename: testing.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

import asyncio
import zlib
from collections.abc import Mapping

import numpy

import jaeger
from jaeger import FPS, config, utils
from jaeger.commands import CommandID
from jaeger.interfaces import Message, VirtualBus
from jaeger.maskbits import BootloaderStatus, PositionerStatus, ResponseCode
from jaeger.positioner import Positioner
from jaeger.target.tools import get_wok_data
from jaeger.utils.helpers import StatusMixIn


__all__ = ["MockFPS", "VirtualFPS", "VirtualPositioner"]


TIME_STEP = config["positioner"]["time_step"]
MOTOR_STEPS = config["positioner"]["motor_steps"]
SAFE_BETA = [165, 179]


class VirtualFPS(jaeger.FPS):
    """A mock Focal Plane System for testing and development.

    This class listens to a virtual bus and responds as if real positioners were
    plugged into the system.

    """

    # Never read or modify the list of disabled positioners of the real array.
    persist_disabled = False

    def __post_init__(self):
        self.can = "virtual"
        self.ieb = True
        self.observatory = "APO"

        super().__post_init__()

        self._vpositioner_bus = VirtualBus(config["profiles"]["virtual"]["channel"])
        self._vpositioners = {}

        asyncio.create_task(self.process_messages())

    def add_virtual_positioner(self, pid: int):
        self._vpositioners[pid] = VirtualPositioner(pid, bus=self._vpositioner_bus)

    def _check_fibre_assignments(self, *args, **kwargs):
        pass

    async def process_messages(self):
        while True:
            msg = await self._vpositioner_bus.get()

            if msg is None:
                continue

            arbitration_id = msg.arbitration_id
            positioner_id, command_id, uid, __ = utils.parse_identifier(arbitration_id)

            if positioner_id != 0 and positioner_id not in self._vpositioners:
                continue

            if positioner_id == 0:
                await asyncio.gather(
                    *[
                        vp.process_message(msg, positioner_id, command_id, uid)
                        for vp in self._vpositioners.values()
                    ]
                )
            else:
                vp = self._vpositioners[positioner_id]
                await vp.process_message(msg, positioner_id, command_id, uid)


class VirtualPositioner(StatusMixIn):
    """A virtual positioner that listen to CAN commands.

    An object of `.VirtualPositioner` represents a real positioner firmware.
    It knows it's own state at any time and replies.

    Parameters
    ----------

    positioner_id
        The ID of the positioner.
    centre
        A tuple of two floats indicating where on the focal plane the
        positioner is located.
    position
        A tuple of two floats indicating the angles of the alpha and beta arms.
    speed
        A tuple of two float indicating the RPM on the input for alpha and
        beta.
    firmware
        The firmware version, as a string with the format `AB.CD.EF`.

    """

    #: The initial status of the positioner. Represents a positioner that
    #: is not moving and is fully calibrated.
    _initial_status = (
        PositionerStatus.SYSTEM_INITIALIZED
        | PositionerStatus.DISPLACEMENT_COMPLETED
        | PositionerStatus.DISPLACEMENT_COMPLETED_ALPHA
        | PositionerStatus.DISPLACEMENT_COMPLETED_BETA
        | PositionerStatus.POSITION_RESTORED
        | PositionerStatus.DATUM_ALPHA_INITIALIZED
        | PositionerStatus.DATUM_BETA_INITIALIZED
        | PositionerStatus.MOTOR_ALPHA_CALIBRATED
        | PositionerStatus.MOTOR_BETA_CALIBRATED
        | PositionerStatus.CLOSED_LOOP_ALPHA
        | PositionerStatus.CLOSED_LOOP_BETA
    )

    def __init__(
        self,
        positioner_id: int,
        bus: VirtualBus | None = None,
        centre: tuple | None = None,
        position: tuple[float, float] = (0.0, 0.0),
        speed: tuple | None = None,
        firmware: str = "10.11.12",
    ):
        self.positioner_id = positioner_id
        self.centre = centre or (None, None)

        self.position = position
        self.speed = speed or (
            config["positioner"]["motor_speed"],
            config["positioner"]["motor_speed"],
        )

        self.firmware = firmware
        self._initial_firmware = firmware

        # To be used for a firmware upgrade.
        self._crc32 = 0
        self._firmware_size = 0
        self._firmware_received = b""

        self.number_trajectories = 1

        # Trajectory simulation. Number of expected alpha and beta points,
        # the points received, and the task that simulates the move.
        self._trajectory_n_points: tuple[int, int] = (0, 0)
        self._trajectory_points: list[tuple[float, float]] = []
        self._trajectory_task: asyncio.Task | None = None

        self.bus = bus

        StatusMixIn.__init__(
            self,
            PositionerStatus,
            initial_status=self._initial_status,
        )

    async def process_message(self, msg, positioner_id, command_id, uid):
        """Processes incoming commands from the bus."""

        command_id = CommandID(command_id)
        assert isinstance(command_id, CommandID)

        command = command_id.get_command_class()

        if positioner_id == 0 and not command.broadcastable:
            self.reply(
                command_id,
                uid,
                response_code=ResponseCode.INVALID_BROADCAST_COMMAND,
            )
            return

        if command_id == CommandID.GET_ID:
            self.reply(command_id, uid)

        elif command_id == CommandID.GET_FIRMWARE_VERSION:
            data_firmware = command.encode(self.firmware)  # type: ignore
            self.reply(command_id, uid, data=data_firmware)

        elif command_id == CommandID.GET_STATUS:
            data_status = utils.int_to_bytes(self.status.value, "u8")
            self.reply(command_id, uid, data=data_status)

        elif command_id == CommandID.GET_NUMBER_TRAJECTORIES:
            data_status = utils.int_to_bytes(self.number_trajectories)
            self.reply(command_id, uid, data=data_status)

        elif command_id in [
            CommandID.GO_TO_ABSOLUTE_POSITION,
            CommandID.GO_TO_RELATIVE_POSITION,
        ]:
            asyncio.create_task(self.process_goto(msg))

        elif command_id == CommandID.GET_ACTUAL_POSITION:
            data_position = command.encode(*self.position)  # type: ignore
            self.reply(command_id, uid, data=data_position)

        elif command_id == CommandID.SET_SPEED:
            data_speed = command.encode(*self.speed)  # type: ignore
            self.reply(command_id, uid, data=data_speed)

        elif command_id == CommandID.START_FIRMWARE_UPGRADE:
            if not self.is_bootloader():
                self.reply(
                    command_id,
                    uid,
                    response_code=ResponseCode.INVALID_COMMAND,
                )
                return

            try:
                data = msg.data
                firmware_size = utils.bytes_to_int(data[0:4], "u4")
                crc32 = utils.bytes_to_int(data[4:9], "u4")
            except Exception:
                self.reply(
                    command_id,
                    uid,
                    response_code=ResponseCode.INVALID_COMMAND,
                )
                return

            self._firmware_size = firmware_size
            self._crc32 = crc32
            self._firmware_received = b""

            self.reply(command_id, uid)

        elif command_id == CommandID.SEND_FIRMWARE_DATA:
            asyncio.create_task(self.process_firmware_data(uid, msg.data))

        elif command_id == CommandID.SEND_NEW_TRAJECTORY:
            n_alpha = utils.bytes_to_int(msg.data[0:4])
            n_beta = utils.bytes_to_int(msg.data[4:8])
            self._trajectory_n_points = (n_alpha, n_beta)
            self._trajectory_points = []
            self.reply(command_id, uid)

        elif command_id == CommandID.SEND_TRAJECTORY_DATA:
            steps = utils.bytes_to_int(msg.data[0:4], "i4")
            time_steps = utils.bytes_to_int(msg.data[4:8], "i4")
            angle = steps / MOTOR_STEPS * 360.0

            if angle < 0 or angle > 360:
                self.reply(command_id, uid, ResponseCode.VALUE_OUT_OF_RANGE)
                return

            self._trajectory_points.append((angle, time_steps * TIME_STEP))
            self.reply(command_id, uid)

        elif command_id == CommandID.START_TRAJECTORY:
            self.start_trajectory()
            self.reply(command_id, uid)

        elif command_id in [
            CommandID.STOP_TRAJECTORY,
            CommandID.SEND_TRAJECTORY_ABORT,
        ]:
            self.stop_trajectory()
            self.reply(command_id, uid)

        else:
            # Should be a valid command or CommandID(command_id) would
            # have failed. Just return OK.
            self.reply(command_id, uid)

    def reply(self, command_id, uid, response_code=None, data=None):
        response_code = response_code or ResponseCode.COMMAND_ACCEPTED

        if isinstance(data, (bytearray, bytes)):
            data = [data]
        elif not data:
            data = [None]

        reply_id = utils.get_identifier(
            self.positioner_id,
            command_id,
            uid=uid,
            response_code=response_code,
        )

        for data_chunk in data:
            message = Message(
                arbitration_id=reply_id,
                is_extended_id=True,
                data=data_chunk,
            )
            # if self.notifier:
            #     self.notifier.bus.send(message)
            assert self.bus
            self.bus.send(message)

    async def process_firmware_data(self, uid, data):
        """Processes ``SEND_FIRMWARE_DATA`` commands."""

        command_id = CommandID.SEND_FIRMWARE_DATA

        if len(data) > 8:
            self.reply(
                command_id,
                uid,
                response_code=ResponseCode.VALUE_OUT_OF_RANGE,
            )
            return

        self._firmware_received += data

        fw_size = len(self._firmware_received)

        if fw_size > self._firmware_size:
            self.reply(
                command_id,
                uid,
                response_code=ResponseCode.VALUE_OUT_OF_RANGE,
            )
        elif fw_size == self._firmware_size:
            if zlib.crc32(self._firmware_received) != self._crc32:
                self.reply(
                    command_id,
                    uid,
                    response_code=ResponseCode.VALUE_OUT_OF_RANGE,
                )
            else:
                self.firmware = self._firmware_received.decode("utf-8")[-8:]
                self.reply(command_id, uid)
        else:
            self.reply(command_id, uid)

    async def process_goto(self, message):
        """Process an absolute or relative goto command."""

        __, command_id, uid, __ = utils.parse_identifier(message.arbitration_id)

        command_id = CommandID(command_id)
        assert isinstance(command_id, CommandID)

        command = command_id.get_command_class()

        data = message.data
        alpha_move, beta_move = command.decode(data)  # type: ignore

        if command_id == CommandID.GO_TO_RELATIVE_POSITION:
            target_alpha = self.position[0] + alpha_move
            target_beta = self.position[1] + beta_move
        else:
            target_alpha = alpha_move
            target_beta = beta_move
            alpha_move = target_alpha - self.position[0]
            beta_move = target_beta - self.position[1]

        if (
            target_alpha < 0
            or target_beta < 0
            or target_alpha > 360
            or target_beta > 360
        ):
            self.reply(command_id, uid, ResponseCode.VALUE_OUT_OF_RANGE)
            return

        if alpha_move == 0.0:
            alpha_move_time = 0.0
        else:
            alpha_move_time = int(
                utils.get_goto_move_time(abs(alpha_move), self.speed[0]) / TIME_STEP
            )

        if beta_move == 0.0:
            beta_move_time = 0.0
        else:
            beta_move_time = int(
                utils.get_goto_move_time(abs(beta_move), self.speed[1]) / TIME_STEP
            )

        self.reply(
            command_id,
            uid,
            ResponseCode.COMMAND_ACCEPTED,
            data=[
                utils.int_to_bytes(alpha_move_time, "i4")
                + utils.int_to_bytes(beta_move_time, "i4")
            ],
        )

        self.status ^= (
            PositionerStatus.DISPLACEMENT_COMPLETED
            | PositionerStatus.DISPLACEMENT_COMPLETED_ALPHA
            | PositionerStatus.DISPLACEMENT_COMPLETED_BETA
        )
        self.status |= (
            PositionerStatus.TRAJECTORY_ALPHA_RECEIVED
            | PositionerStatus.TRAJECTORY_BETA_RECEIVED
        )

        await asyncio.sleep(
            max(alpha_move_time * TIME_STEP, beta_move_time * TIME_STEP)
        )

        self.position = (target_alpha, target_beta)

        self.status |= (
            PositionerStatus.DISPLACEMENT_COMPLETED
            | PositionerStatus.DISPLACEMENT_COMPLETED_ALPHA
            | PositionerStatus.DISPLACEMENT_COMPLETED_BETA
        )

    def start_trajectory(self):
        """Starts a trajectory, if one has been fully received.

        The positioner does not follow the trajectory point by point. Instead
        it stays in its initial position for the duration of the trajectory
        and then moves to the final point of each arm.

        """

        n_alpha, n_beta = self._trajectory_n_points
        points = self._trajectory_points

        if n_alpha == 0 or n_beta == 0 or len(points) != n_alpha + n_beta:
            return

        alpha_points = points[:n_alpha]
        beta_points = points[n_alpha:]

        move_time = max(alpha_points[-1][1], beta_points[-1][1])
        end_position = (alpha_points[-1][0], beta_points[-1][0])

        self._trajectory_n_points = (0, 0)
        self._trajectory_points = []

        self.status &= ~(
            PositionerStatus.DISPLACEMENT_COMPLETED
            | PositionerStatus.DISPLACEMENT_COMPLETED_ALPHA
            | PositionerStatus.DISPLACEMENT_COMPLETED_BETA
        )

        self._trajectory_task = asyncio.create_task(
            self._move_trajectory(move_time, end_position)
        )

    async def _move_trajectory(self, move_time: float, end_position: tuple):
        """Simulates the trajectory move."""

        await asyncio.sleep(move_time)

        self.position = end_position
        self._set_displacement_completed()

        self._trajectory_task = None

    def stop_trajectory(self):
        """Stops an ongoing trajectory and discards any received trajectory data."""

        self._trajectory_n_points = (0, 0)
        self._trajectory_points = []

        if self._trajectory_task is not None:
            self._trajectory_task.cancel()
            self._trajectory_task = None
            self._set_displacement_completed()

    def _set_displacement_completed(self):
        """Marks the displacement as completed."""

        self.status |= (
            PositionerStatus.DISPLACEMENT_COMPLETED
            | PositionerStatus.DISPLACEMENT_COMPLETED_ALPHA
            | PositionerStatus.DISPLACEMENT_COMPLETED_BETA
        )

    def reset(self):
        """Resets the positioner."""

        self.position = (0.0, 0.0)
        self.status = self._initial_status
        self.firmware = self._initial_firmware

    def is_bootloader(self):
        """Returns `True` if the positioner is in bootloader mode."""

        return self.firmware.split(".")[1] == "80"

    def set_bootloader(self, bootloader=True):
        """Sets the positioner in bootloader mode."""

        firmware_chunks = self.firmware.split(".")

        if bootloader:
            firmware_chunks[1] = "80"
            self.flags = BootloaderStatus
            self.status = BootloaderStatus.BOOTLOADER_INIT
        else:
            firmware_chunks[1] = self._initial_firmware.split(".")[1]
            self.flags = PositionerStatus
            self.status = self._initial_status

        self.firmware = ".".join(firmware_chunks)


class MockFPS(FPS):
    """A mock of the FPS class.

    Implements some basic functionality of the FPS class for testing, mainly
    meant for testing the `.Design`, `.Configuration`, and path generation
    routines.

    Parameters
    ----------
    observatory
        The observatory for which to create the mock FPS.
    positioner_data
        A mapping of positioner ID to a dictionary of states, which can include
        the ``alpha`` and ``beta`` positions, whether it is ``disabled`` or
        ``offline``. The remaining positioners are assumed to be folded and enabled.
    random
        When ``True``, the positioners are placed randomly on the focal plane (always
        with the beta arm in a safe configuration). Positioners with data provided
        in ``positioner_data`` are still placed at the provided position.

    """

    def __init__(
        self,
        observatory: str,
        positioner_data: Mapping[int, Mapping[str, float | bool]] = {},
        random: bool = False,
    ):
        alpha0, beta0 = config["kaiju"]["lattice_position"]

        self.observatory = observatory

        self._positioner_data = positioner_data
        self.wok_data = get_wok_data(observatory)

        for positioner_id in self.wok_data["positionerID"]:
            positioner = Positioner(positioner_id, self)

            if random is False:
                positioner.alpha = alpha0
                positioner.beta = beta0
            else:
                positioner.alpha = float(numpy.random.uniform(0, 360))
                positioner.beta = float(numpy.random.uniform(*SAFE_BETA))

            if positioner_id in positioner_data:
                data = positioner_data[positioner_id]
                if "alpha" in data:
                    positioner.alpha = data["alpha"]
                if "beta" in data:
                    positioner.beta = data["beta"]
                if "disabled" in data:
                    positioner.disabled = bool(data["disabled"])
                if "offline" in data:
                    positioner.offline = bool(data["offline"])

            self[positioner_id] = positioner

        self._locked = False

        self._configuration = None
        self._previous_configurations = []

    def rearrange(self, new_positions: Mapping[int, Mapping[str, float | bool]]):
        """Reset the positioner to a new configuration."""

        self.clear()
        self.__init__(self.observatory, new_positions)

    def randomise(self):
        """Randomises all the positioners."""

        for positioner in self.values():
            positioner.alpha = float(numpy.random.uniform(0, 360))
            positioner.beta = float(numpy.random.uniform(*SAFE_BETA))

    def fold(self):
        """Folds all the positioners."""

        alpha0, beta0 = config["kaiju"]["lattice_position"]

        for positioner in self.values():
            positioner.alpha = alpha0
            positioner.beta = beta0

    async def update_position(self, *args, **kwargs) -> numpy.ndarray | bool:
        """Override ``update_position`` to do nothing."""

        return self.get_positions()
