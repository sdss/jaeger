#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2019-11-23
# @Filename: test_fps.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import asyncio
import copy
import importlib
import os
import pathlib
from unittest.mock import AsyncMock, MagicMock

import numpy
import pytest

from drift import Relay

import jaeger
from jaeger import config
from jaeger.can import INTERFACES, JaegerCAN
from jaeger.commands import CommandID
from jaeger.commands.bootloader import GetFirmwareVersion
from jaeger.commands.trajectory import StartTrajectory
from jaeger.exceptions import FPSLockedError, JaegerError, JaegerUserWarning
from jaeger.fps import FPS, BaseFPS
from jaeger.maskbits import CommandStatus, FPSStatus, PositionerStatus, ResponseCode
from jaeger.testing import VirtualFPS


fps_module = importlib.import_module("jaeger.fps")


@pytest.mark.usefixtures("vpositioners")
async def test_vfps(vfps):
    assert isinstance(vfps, VirtualFPS)


async def test_get_id(vfps, vpositioners):
    command = await vfps.send_command(
        "GET_ID",
        positioner_ids=0,
        n_positioners=len(vpositioners),
    )
    assert len(command.replies) == len(vpositioners)


async def test_initialise(vfps, vpositioners):
    await vfps.initialise()

    assert len(vfps) == len(vpositioners)

    positioner1 = vfps[1]

    motor_speed = jaeger.config["positioner"]["motor_speed"]
    assert positioner1.speed == (motor_speed, motor_speed)

    assert positioner1.position == (0.0, 0.0)

    assert positioner1.firmware == "10.11.12"


@pytest.mark.usefixtures("vpositioners")
async def test_pollers(vfps):
    await vfps.initialise()

    assert vfps.pollers.status.name == "status"
    assert vfps.pollers.position.name == "position"

    assert vfps.pollers["status"].name == "status"
    assert vfps.pollers["position"].name == "position"

    assert vfps.pollers.status.running
    assert vfps.pollers.position.running


@pytest.mark.usefixtures("vpositioners")
async def test_stop_pollers(vfps):
    await vfps.initialise()
    await vfps.pollers.stop()

    assert not vfps.pollers.status.running
    assert not vfps.pollers.position.running


async def test_pollers_delay(vfps, vpositioners):
    await vfps.initialise()
    await vfps.pollers.set_delay(0.01, immediate=True)

    vpositioners[1].status |= PositionerStatus.HALL_ALPHA_DISABLE
    vpositioners[1].position = (180.0, 180.0)

    await asyncio.sleep(0.1)

    assert vfps[1].position == (180.0, 180.0)
    assert PositionerStatus.HALL_ALPHA_DISABLE in vpositioners[1].status

    await vfps.pollers.stop()


@pytest.mark.usefixtures("vpositioners")
async def test_ieb(vfps):
    sync = vfps.ieb.get_device("DO1.SYNC")
    assert isinstance(sync, Relay)

    assert (await sync.read())[0] == "open"


@pytest.mark.usefixtures("vpositioners")
async def test_positioner_disabled_send_command_fails_broadcast(vfps, mocker):
    vfps[2].disabled = True

    # All broadcastable commands are safe, so we need to make one unsafe.
    mocker.patch.object(StartTrajectory, "safe", False)

    with pytest.raises(JaegerError, match="Some positioners are disabled."):
        await vfps.send_command("START_TRAJECTORY", positioner_ids=0)


@pytest.mark.usefixtures("vpositioners")
async def test_positioner_disabled_send_command_fails(vfps):
    await vfps.initialise()
    vfps[2].disabled = True

    with pytest.raises(JaegerError) as err:
        await vfps.send_command("GO_TO_ABSOLUTE_POSITION", positioner_ids=2)

    assert "Some commanded positioners are disabled." in str(err)


@pytest.mark.usefixtures("vpositioners")
async def test_positioner_disabled_send_to_all(vfps):
    await vfps.initialise()
    vfps[2].disabled = True

    cmd = await vfps.send_command("GET_ID", positioner_ids=None)
    assert len(cmd.replies) == len(vfps) - 1


@pytest.mark.usefixtures("vpositioners")
async def test_vfps_add_positioner(vfps: VirtualFPS):
    vpos = jaeger.Positioner(100)
    vfps.add_positioner(vpos)

    assert len(vfps) == 6


@pytest.mark.usefixtures("vpositioners")
async def test_vfps_add_positioner_exists(vfps: VirtualFPS):
    vpos = jaeger.Positioner(1)
    with pytest.raises(JaegerError):
        vfps.add_positioner(vpos)


@pytest.mark.usefixtures("vpositioners")
async def test_fps_bad_ieb_file():
    vbus = JaegerCAN("virtual", ["virtual"])

    with pytest.warns(JaegerUserWarning):
        fps = FPS(vbus, ieb=pathlib.Path("/some/bad/file.yaml"))
    assert fps.ieb is None


@pytest.mark.usefixtures("vpositioners")
async def test_fps_ieb_none():
    vbus = JaegerCAN("virtual", ["virtual"])

    fps = FPS(vbus, ieb=False)
    assert fps.ieb is None


@pytest.mark.usefixtures("vpositioners")
async def test_fps_ieb_bad_type():
    vbus = JaegerCAN("virtual", ["virtual"])

    with pytest.raises(ValueError):
        FPS(vbus, ieb=[1, 2, 3])  # type: ignore


@pytest.mark.usefixtures("vpositioners")
async def test_fps_add_positioner():
    vbus = JaegerCAN("virtual", ["virtual"])
    fps = await FPS.create(vbus)

    fps.add_positioner(5, interface=0, bus=1)  # Add positioner zero to first interface
    assert fps.positioner_to_bus[5] == (vbus.interfaces[0], 1)


@pytest.mark.usefixtures("vpositioners")
async def test_disable_collision(vfps, monkeypatch):
    monkeypatch.setitem(
        jaeger.config["fps"],
        "disable_collision_detection_positioners",
        [2],
    )

    with pytest.warns(
        JaegerUserWarning,
        match=r"Disabling collision detection for positioners: \[2\]\.",
    ):
        await vfps.initialise()


@pytest.mark.usefixtures("vpositioners")
async def test_open_loop_positioners(vfps, monkeypatch):
    monkeypatch.setitem(jaeger.config["fps"], "open_loop_positioners", [3])

    with pytest.warns(
        JaegerUserWarning,
        match=r"Setting open loop mode for positioners: \[3\]\.",
    ):
        await vfps.initialise()


@pytest.mark.usefixtures("vpositioners")
async def test_lock_unlock(vfps):
    assert vfps.locked is False

    await vfps.lock(by=[1], snapshot=False)

    assert vfps.locked is True
    assert vfps.locked_by == [1]

    with pytest.raises(FPSLockedError):
        await vfps.send_command("GO_TO_ABSOLUTE_POSITION", positioner_ids=1)

    await vfps.unlock()
    assert vfps.locked is False
    assert vfps.locked_by == []


@pytest.mark.usefixtures("vpositioners")
async def test_lock_snapshot_no_locked_by(vfps, mocker):
    save_snapshot = mocker.patch.object(vfps, "save_snapshot", return_value="a.pdf")

    with pytest.warns(JaegerUserWarning, match="Snapshot for locked FPS"):
        await vfps.lock()

    assert vfps.locked
    save_snapshot.assert_called_once_with(highlight=None)


@pytest.mark.usefixtures("vpositioners")
async def test_unlock_fails(vfps, mocker):
    # Stop the pollers so that they do not overwrite the status.
    await vfps.pollers.stop()
    mocker.patch.object(vfps, "update_status")

    await vfps.lock(snapshot=False)
    vfps[1].status = PositionerStatus.COLLISION_BETA

    with pytest.raises(JaegerError, match="Cannot unlock the FPS"):
        await vfps.unlock()

    assert vfps.locked


@pytest.mark.parametrize("positioner_ids", [[1], [1, 2, 3]])
async def test_goto_cowboy(vfps, vpositioners, positioner_ids):
    new_positions = {pid: (10.0, 20.0) for pid in positioner_ids}
    await vfps.goto(new_positions, go_cowboy=True, save_snapshot=False)

    for pid in vfps.positioners:
        expected = (10.0, 20.0) if pid in positioner_ids else (0.0, 0.0)
        assert vpositioners[pid].position == pytest.approx(expected, abs=0.01)
        assert vfps[pid].position == pytest.approx(expected, abs=0.01)


async def test_goto_fails(vfps, vpositioners, mocker):
    mocker.patch("jaeger.fps.goto", side_effect=JaegerError)
    with pytest.raises(JaegerError):
        await vfps.goto({1: (10, 10)})


async def test_reinitialise_disabled(vfps, vpositioners):
    vfps[2].disabled = True

    await vfps.initialise(keep_disabled=True)
    assert vfps[2].disabled


async def test_reinitialise_reenabled(vfps, vpositioners):
    vfps[2].disabled = True
    await vfps.initialise(keep_disabled=True)

    vfps[2].disabled = False
    vfps[2].offline = False

    await vfps.initialise(keep_disabled=True)
    assert vfps[2].disabled is False


async def test_reinitialise_locked(vfps, vpositioners):
    vpositioners[1].status |= PositionerStatus.COLLISION_BETA
    await vfps.initialise()

    assert vfps.locked


# jaeger.fps is not shadowed but use the same pattern as in other test files.
fps_module = importlib.import_module("jaeger.fps")

PS = PositionerStatus
ALPHA0, BETA0 = config["kaiju"]["lattice_position"]


def override_reply(
    monkeypatch, vpositioner, command_id, response_code=None, times=None
):
    """Overrides the reply of a virtual positioner to a command.

    If ``response_code=None`` the positioner does not reply. After ``times``
    overrides the original behaviour is restored.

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


@pytest.fixture()
async def fps(vfps, vpositioners):
    """The virtual FPS with five positioners and the pollers stopped."""

    await vfps.pollers.stop()

    yield vfps


class FakeBus:
    def __init__(self, channel, **kwargs):
        self.channel = channel

    async def open(self):
        return False


# Instance handling


async def test_get_instance_cached(vfps, mocker):
    warning = mocker.patch.object(fps_module.log, "warning")

    assert VirtualFPS.get_instance() is vfps
    assert VirtualFPS.get_instance(can="virtual") is vfps

    warning.assert_called_once()


async def test_new_instance_fails(vfps):
    with pytest.raises(JaegerError, match="An instance of FPS is already running"):
        VirtualFPS()


async def test_base_fps_add_positioner_bad_type(vfps):
    with pytest.raises(TypeError, match="Invalid parameter positioner"):
        BaseFPS.add_positioner(vfps, "1")  # type: ignore


async def test_unknown_config_file(monkeypatch):
    monkeypatch.setattr(config, "_CONFIG_FILE", None)

    with pytest.warns(JaegerUserWarning, match="Unknown configuration file"):
        fps = FPS(JaegerCAN("virtual", ["jaeger_test_fps"]), ieb=False)

    fps.discard()


async def test_ieb_relative_path():
    with pytest.warns(JaegerUserWarning, match="cannot be loaded"):
        fps = FPS(JaegerCAN("virtual", ["jaeger_test_fps"]), ieb="bad_ieb.yaml")

    assert fps.ieb is None
    fps.discard()


async def test_ieb_dict(ieb_config_file):
    from sdsstools import read_yaml_file

    from jaeger.ieb import IEB

    ieb_config = dict(read_yaml_file(ieb_config_file))
    fps = FPS(JaegerCAN("virtual", ["jaeger_test_fps"]), ieb=ieb_config)

    assert isinstance(fps.ieb, IEB)
    fps.discard()


def test_copy(mock_fps):
    assert copy.copy(mock_fps) is mock_fps
    assert copy.deepcopy(mock_fps) is mock_fps


async def test_context_manager(vfps, mocker):
    initialise = mocker.patch.object(vfps, "initialise")
    shutdown = mocker.patch.object(vfps, "shutdown")

    async with vfps as fps:
        assert fps is vfps
        initialise.assert_called_once()

    shutdown.assert_called_once()


# Lock file


async def test_lock_file(monkeypatch, tmp_path):
    lock_file = str(tmp_path / "lock" / "jaeger.lock")
    monkeypatch.setattr(fps_module, "LOCK_FILE", lock_file)
    monkeypatch.setitem(config["fps"], "use_lock", True)

    fps = FPS(JaegerCAN("virtual", ["jaeger_test_fps"]), ieb=False)

    try:
        await fps.start_can()
        assert fps.pid_lock is not None
        assert os.path.exists(lock_file)

        fps2 = FPS.__new__(VirtualFPS)
        fps2.pid_lock = None
        fps2.can = JaegerCAN("virtual", ["jaeger_test_fps"])

        with pytest.raises(JaegerError, match="Failed creating lock file"):
            await FPS.start_can(fps2)

    finally:
        if fps.pid_lock:
            fps.pid_lock.close()
        if isinstance(fps.can, JaegerCAN):
            fps.can.stop()
        fps.discard()


# Configuration


async def test_configuration_setter(mock_fps):
    mock_fps._configuration = None
    mock_fps._previous_configurations = []

    configurations = [MagicMock(name=f"conf{ii}") for ii in range(15)]
    for configuration in configurations:
        mock_fps.configuration = configuration

    assert mock_fps.configuration is configurations[-1]
    assert mock_fps._previous_configurations == configurations[-11:-1]


# Initialise


async def test_initialise_no_interfaces(monkeypatch):
    monkeypatch.setitem(INTERFACES, "fake", {"class_": FakeBus, "multibus": False})

    fps = FPS(JaegerCAN("fake", ["chan"]), ieb=False)

    try:
        with pytest.warns(JaegerUserWarning, match="CAN interfaces not found"):
            await fps.initialise()
    finally:
        assert isinstance(fps.can, JaegerCAN)
        fps.can.stop()
        fps.discard()


async def test_initialise_no_positioners(vfps):
    with pytest.warns(JaegerUserWarning, match="No positioners found"):
        await vfps.initialise()

    assert len(vfps) == 0
    assert vfps.initialised


async def test_initialise_firmware_fails(fps, mocker):
    send_command = fps.send_command

    def _send_command(command, *args, **kwargs):
        if command == CommandID.GET_FIRMWARE_VERSION:
            failed = GetFirmwareVersion(0, timeout=1)
            failed.cancel()
            return failed
        return send_command(command, *args, **kwargs)

    mocker.patch.object(fps, "send_command", side_effect=_send_command)

    with pytest.raises(JaegerError, match="Failed retrieving firmware version"):
        await fps.initialise()


async def test_initialise_different_firmware(fps, vpositioners):
    vpositioners[2].firmware = "10.11.13"

    with pytest.warns(JaegerUserWarning, match="different firmware versions"):
        await fps.initialise(start_pollers=False)


async def test_initialise_positioner_fails(fps, vpositioners):
    vpositioners[2].status &= ~PS.DATUM_ALPHA_INITIALIZED

    with pytest.raises(JaegerError, match="Some positioners failed to initialise"):
        await fps.initialise()


async def test_initialise_bootloader(fps, vpositioners, mocker):
    for vpositioner in vpositioners.values():
        vpositioner.set_bootloader()

    stop_trajectory = mocker.spy(fps, "stop_trajectory")

    with pytest.warns(JaegerUserWarning, match="booloader mode"):
        await fps.initialise()

    assert fps.is_bootloader()
    stop_trajectory.assert_not_called()
    assert not fps.pollers.running


async def test_initialise_precise_moves_not_disabled(fps, vpositioners, mocker):
    vpositioners[1].firmware = "04.01.16"
    log_error = mocker.patch.object(fps_module.log, "error")

    with pytest.warns(JaegerUserWarning, match="different firmware"):
        await fps.initialise(start_pollers=False)

    log_error.assert_called_once_with(
        "Unable to disable precise moves for some positioners."
    )


@pytest.mark.parametrize("safe_mode,min_beta", [(True, 160), ({"min_beta": 165}, 165)])
async def test_initialise_safe_mode(fps, monkeypatch, safe_mode, min_beta):
    monkeypatch.setitem(config, "safe_mode", safe_mode)

    with pytest.warns(JaegerUserWarning, match=f"Minimum beta is {min_beta} degrees"):
        await fps.initialise(start_pollers=False)


async def test_initialise_disabled_positioners(fps, monkeypatch):
    monkeypatch.setitem(config["fps"], "disabled_positioners", [3])

    await fps.initialise(start_pollers=False)

    assert fps[3].disabled
    assert fps.disabled == {3}

    # With keep_disabled=False the list is cleared, but disabled_positioners
    # is still applied.
    await fps.initialise(start_pollers=False, keep_disabled=False)
    assert fps.disabled == {3}


async def test_initialise_offline_positioners(fps, monkeypatch):
    monkeypatch.setitem(
        config["fps"],
        "offline_positioners",
        {2: [20.0, 170.0], 10: [10.0, 175.0]},
    )

    await fps.initialise(start_pollers=False)

    for pid, (alpha, beta) in [(2, (20.0, 170.0)), (10, (10.0, 175.0))]:
        assert fps[pid].offline
        assert fps[pid].disabled
        assert fps[pid].position == (alpha, beta)
        assert pid in fps.disabled

    # Offline positioners are not polled.
    await fps.update_position()
    assert fps[10].position == (10.0, 175.0)


async def test_initialise_locked_no_loop_changes(fps, vpositioners, monkeypatch):
    vpositioners[1].status |= PS.COLLISION_BETA

    monkeypatch.setitem(
        config["fps"],
        "disable_collision_detection_positioners",
        [2],
    )
    monkeypatch.setitem(config["fps"], "open_loop_positioners", [3])

    with pytest.warns(JaegerUserWarning) as record:
        await fps.initialise(start_pollers=False)

    messages = [str(warning.message) for warning in record]
    assert "The FPS was collided and has been locked." in messages
    assert "The FPS is locked. Cannot disable collision detection" in messages
    assert "The FPS is locked. Cannot set open loop mode." in messages

    assert fps.locked
    assert fps.locked_by == [1]


async def test_initialise_no_temperature_check(fps):
    await fps.initialise(start_pollers=False, check_low_temperature=False)

    assert fps.status & FPSStatus.TEMPERATURE_UNKNOWN
    assert not fps.status & FPSStatus.TEMPERATURE_NORMAL


async def test_check_fibre_assignments(fps):
    with (
        pytest.warns(JaegerUserWarning) as record,
        pytest.raises(JaegerError, match="do not match fiberAssignments"),
    ):
        FPS._check_fibre_assignments(fps)

    messages = [str(warning.message) for warning in record]

    # Positioner 3 is in the APO fibre assignments. Positioner 1 is not.
    assert "Positioner 1 is connected but not in fiberAssigments." in messages
    assert "Positioner 3 is connected but not in fiberAssigments." not in messages
    assert "Positioner 16 is in fiberAssigments but not connected." in messages


async def test_check_fibre_assignments_no_coordio(fps, monkeypatch):
    monkeypatch.setattr(fps_module, "calibration", None)

    with pytest.raises(JaegerError, match="coordio.calibrations failed to import"):
        FPS._check_fibre_assignments(fps)


async def test_get_positioner_bus_map(fps, monkeypatch, mocker):
    interface = MagicMock()

    reply = MagicMock()
    reply.positioner_id = 1
    reply.message.interface = interface
    reply.message.bus = 2

    command = asyncio.get_running_loop().create_future()
    command.set_result(None)
    command.replies = [reply]  # type: ignore

    send_command = mocker.patch.object(fps, "send_command", return_value=command)
    monkeypatch.setattr(fps.can, "multibus", True)

    await fps._get_positioner_bus_map()

    assert send_command.call_args.args[0] == CommandID.GET_ID
    assert fps.positioner_to_bus[1] == (interface, 2)


# Status


async def test_async_status(temperature_fps):
    fps = temperature_fps
    generator = fps.async_status()

    assert await generator.__anext__() == fps.status

    # Clear status changes that happened before we started listening.
    fps._FPS__status_event.clear()

    next_status = asyncio.create_task(generator.__anext__())
    await asyncio.sleep(0)

    new_status = FPSStatus.MOVING | FPSStatus.TEMPERATURE_COLD
    fps.set_status(new_status)

    assert await asyncio.wait_for(next_status, 1) == new_status

    await generator.aclose()


async def test_update_status(fps, vpositioners):
    assert await fps.update_status(positioner_ids=1) is True
    assert fps.status & FPSStatus.IDLE

    vpositioners[2].status &= ~PS.DISPLACEMENT_COMPLETED
    assert await fps.update_status()
    assert fps.status & FPSStatus.MOVING
    assert fps.moving

    vpositioners[2].status |= PS.DISPLACEMENT_COMPLETED | PS.COLLISION_ALPHA
    assert await fps.update_status()
    assert fps.status & FPSStatus.COLLIDED

    # Temperature bits are kept.
    assert fps.status & ~FPSStatus.STATUS_BITS != 0


async def test_update_status_disabled_not_considered(fps, vpositioners):
    fps[2].disabled = True
    vpositioners[2].status &= ~PS.DISPLACEMENT_COMPLETED

    assert await fps.update_status()
    assert fps.status & FPSStatus.IDLE


async def test_update_status_no_positioners(vfps):
    assert await vfps.update_status() is True
    assert await vfps.update_position() is True
    assert await vfps.update_firmware_version() is True


async def test_update_status_fails(fps, vpositioners, monkeypatch, mocker):
    override_reply(
        monkeypatch,
        vpositioners[1],
        CommandID.GET_STATUS,
        ResponseCode.INVALID_COMMAND,
    )
    warning = mocker.patch.object(fps_module.log, "warning")

    with pytest.warns(JaegerUserWarning):
        assert await fps.update_status(positioner_ids=[1, 2]) is False

    assert "failed during update status" in warning.call_args.args[0]


async def test_update_status_retry(fps, vpositioners, monkeypatch, mocker):
    counter = override_reply(
        monkeypatch, vpositioners[1], CommandID.GET_STATUS, times=1
    )
    vpositioners[1].status |= PS.COLLISION_BETA

    warning = mocker.patch.object(fps_module.log, "warning")

    assert await fps.update_status(timeout=0.1) is True

    assert counter["n"] == 1
    warning.assert_called_once_with("GET_STATUS timed out. Retrying.")
    assert fps[1].collision


async def test_update_status_no_replies(fps, vpositioners, monkeypatch):
    override_reply(monkeypatch, vpositioners[1], CommandID.GET_STATUS)

    # The broadcast without n_positioners always times out, but positioner
    # 1 does not reply. Its status is not updated.
    fps[1].status = PS.UNKNOWN
    assert await fps.update_status(positioner_ids=[0], timeout=0.05, is_retry=True)

    assert fps[1].status == PS.UNKNOWN
    assert fps[2].status != PS.UNKNOWN


async def test_update_position(fps, vpositioners):
    vpositioners[1].position = (10.0, 20.0)
    vpositioners[2].position = (30.0, 40.0)

    positions = await fps.update_position(positioner_ids=1)

    assert isinstance(positions, numpy.ndarray)
    assert fps[1].position == pytest.approx((10.0, 20.0))
    assert fps[2].position == (0.0, 0.0)

    # Disabled positioners are not updated.
    fps[2].disabled = True
    await fps.update_position()
    assert fps[2].position == (0.0, 0.0)


async def test_update_position_not_initialised(fps, mocker):
    for positioner in fps.values():
        positioner.firmware = "10.80.12"

    send_command = mocker.spy(fps, "send_command")

    positions = await fps.update_position()

    assert isinstance(positions, numpy.ndarray) and len(positions) == 0
    send_command.assert_not_called()


async def test_update_position_fails(fps, vpositioners, monkeypatch, mocker):
    override_reply(
        monkeypatch,
        vpositioners[1],
        CommandID.GET_ACTUAL_POSITION,
        ResponseCode.INVALID_COMMAND,
    )
    log_error = mocker.patch.object(fps_module.log, "error")

    with pytest.warns(JaegerUserWarning):
        assert await fps.update_position() is False

    log_error.assert_called_once()


async def test_update_position_retry(fps, vpositioners, monkeypatch, mocker):
    counter = override_reply(
        monkeypatch,
        vpositioners[1],
        CommandID.GET_ACTUAL_POSITION,
        times=1,
    )
    vpositioners[1].position = (10.0, 20.0)

    warning = mocker.patch.object(fps_module.log, "warning")

    positions = await fps.update_position(timeout=0.1)

    assert isinstance(positions, numpy.ndarray)
    assert counter["n"] == 1
    warning.assert_called_once_with("GET_ACTUAL_POSITION timed out. Retrying.")
    assert fps[1].position == pytest.approx((10.0, 20.0))


async def test_update_firmware_version(fps, vpositioners):
    vpositioners[3].firmware = "10.11.99"

    assert await fps.update_firmware_version() is True
    assert fps[3].firmware == "10.11.99"


async def test_update_firmware_version_decodes_once(fps, vpositioners, mocker):
    get_firmware = mocker.spy(GetFirmwareVersion, "get_firmware")

    for positioner in fps.values():
        positioner.firmware = None

    assert await fps.update_firmware_version()

    assert get_firmware.call_count == 1
    assert len(fps) > 1
    assert all(positioner.firmware == "10.11.12" for positioner in fps.values())


async def test_update_firmware_version_fails(fps, vpositioners, monkeypatch, mocker):
    override_reply(
        monkeypatch,
        vpositioners[1],
        CommandID.GET_FIRMWARE_VERSION,
        ResponseCode.INVALID_COMMAND,
    )
    log_error = mocker.patch.object(fps_module.log, "error")

    with pytest.warns(JaegerUserWarning):
        assert await fps.update_firmware_version() is False

    log_error.assert_called_once_with("Failed retrieving firmware version.")


async def test_update_firmware_version_retry(fps, vpositioners, monkeypatch, mocker):
    counter = override_reply(
        monkeypatch,
        vpositioners[1],
        CommandID.GET_FIRMWARE_VERSION,
        times=1,
    )
    warning = mocker.patch.object(fps_module.log, "warning")

    assert await fps.update_firmware_version(timeout=0.1) is True

    assert counter["n"] == 1
    warning.assert_called_once_with("GET_FIRMWARE_VERSION timed out. Retrying.")


# Positions


async def test_get_positions(fps, vpositioners):
    vpositioners[1].position = (10.0, 20.0)
    await fps.update_position()
    fps[2].disabled = True

    positions = fps.get_positions(ignore_disabled=True)
    assert positions.shape == (4, 3)
    assert 2 not in positions[:, 0]

    positions_dict = fps.get_positions_dict()
    assert positions_dict[1] == pytest.approx((10.0, 20.0))
    assert 2 in positions_dict
    assert 2 not in fps.get_positions_dict(ignore_disabled=True)


async def test_is_folded(fps, vpositioners):
    assert await fps.is_folded() is False

    for vpositioner in vpositioners.values():
        vpositioner.position = (ALPHA0, BETA0 + 0.5)

    assert await fps.is_folded() is True

    # Disabled positioners are not considered.
    vpositioners[2].position = (90.0, 90.0)
    fps[2].disabled = True
    assert await fps.is_folded() is True


async def test_is_folded_all_disabled(fps, mocker):
    # Updating the positions when all the positioners are disabled sends an
    # empty GET_ACTUAL_POSITION that waits for the timeout (twice), so we mock it.
    mocker.patch.object(fps, "update_position")

    for positioner in fps.values():
        positioner.disabled = True

    assert await fps.is_folded() is False


# Commands


async def test_send_command_can_not_started(fps):
    fps.can._started = False

    try:
        with pytest.raises(JaegerError, match="CAN connection not established"):
            fps.send_command("GET_ID", positioner_ids=1)
    finally:
        fps.can._started = True


async def test_send_command_not_connected(fps):
    with pytest.raises(JaegerError, match="Some positioners are not connected"):
        fps.send_command("GET_STATUS", positioner_ids=[1, 100])


async def test_send_command_int(fps):
    command = await fps.send_command(int(CommandID.GET_ID), positioner_ids=1)

    assert command.status.is_done and not command.status.failed


async def test_send_command_instance(fps):
    from jaeger.commands.status import GetID

    command = await fps.send_command(GetID(1))
    assert len(command.replies) == 1

    # Sending a done command fails.
    with pytest.raises(JaegerError, match="trying to send a done command"):
        fps.send_command(command)


async def test_send_command_bootloader(fps):
    fps[1].firmware = "10.80.12"

    with pytest.raises(JaegerError, match="while in bootloader mode"):
        fps.send_command("GO_TO_DATUMS", positioner_ids=1)

    with pytest.raises(JaegerError, match="while in bootloader mode"):
        fps.send_command("STOP_TRAJECTORY", positioner_ids=0)

    # Bootloader commands are allowed.
    await fps.send_command("GET_STATUS", positioner_ids=1)


async def test_send_command_moving(fps):
    fps.status = FPSStatus.MOVING | FPSStatus.TEMPERATURE_NORMAL

    with pytest.raises(JaegerError, match="Cannot send move command while the FPS"):
        fps.send_command("GO_TO_DATUMS", positioner_ids=1)

    # Non-move commands are fine.
    await fps.send_command("GET_ID", positioner_ids=1)


async def test_send_command_locked_safe(fps):
    fps._locked = True

    await fps.send_command("GET_STATUS", positioner_ids=1)

    with pytest.raises(FPSLockedError):
        fps.send_command("GO_TO_DATUMS", positioner_ids=1)


async def test_send_command_now(fps):
    command = await fps.send_command("GET_ID", positioner_ids=1, now=True)
    assert len(command.replies) == 1


async def test_stop_trajectory(fps, vpositioners, mocker):
    # A running move command is cancelled.
    goto = fps.send_command("GO_TO_ABSOLUTE_POSITION", positioner_ids=1, timeout=5)
    await asyncio.sleep(0.001)

    send_command = mocker.spy(fps, "send_command")
    await fps.stop_trajectory(clear_flags=True)

    assert send_command.call_args.args[0] == "STOP_TRAJECTORY"
    assert goto.done()

    await fps.stop_trajectory()
    assert send_command.call_args.args[0] == "SEND_TRAJECTORY_ABORT"


@pytest.mark.parametrize("clear_flags", [True, False])
async def test_stop_trajectory_wait_for_replies(fps, mocker, clear_flags):
    sleep = mocker.spy(fps_module.asyncio, "sleep")
    send_command = mocker.spy(fps, "send_command")

    await fps.stop_trajectory(clear_flags=clear_flags, wait_for_replies=True)

    # All the positioners replied and there was no fixed wait.
    command = send_command.spy_return
    assert command.status == CommandStatus.DONE
    assert len(command.replies) == len(fps)
    assert mocker.call(fps_module.STOP_DELAY) not in sleep.call_args_list

    # By default the wait is fixed.
    await fps.stop_trajectory(clear_flags=clear_flags)
    assert send_command.spy_return.timeout == 0
    assert mocker.call(fps_module.STOP_DELAY) in sleep.call_args_list


@pytest.mark.parametrize("clear_flags", [True, False])
async def test_stop_trajectory_no_reply(fps, vpositioners, mocker, clear_flags):
    mocker.patch.object(fps_module, "STOP_DELAY", 0.1)
    mocker.patch.object(vpositioners[1], "process_message")
    send_command = mocker.spy(fps, "send_command")

    # Does not fail or wait forever if a positioner does not reply.
    await fps.stop_trajectory(clear_flags=clear_flags, wait_for_replies=True)

    command = send_command.spy_return
    assert command.status == CommandStatus.TIMEDOUT
    assert len(command.replies) == len(fps) - 1


async def test_stop_trajectory_overlap(fps, vpositioners, mocker):
    mocker.patch.object(fps_module, "STOP_DELAY", 0.1)
    stopped = mocker.spy(vpositioners[1], "stop_trajectory")

    # A stop is sent even if another one is still waiting for replies.
    first = asyncio.create_task(
        fps.stop_trajectory(clear_flags=True, wait_for_replies=True)
    )
    await asyncio.sleep(0)
    assert not first.done()

    await fps.stop_trajectory(clear_flags=True)
    await first

    assert stopped.call_count == 2


async def test_abort(fps, mocker):
    stop_trajectory = mocker.patch.object(fps, "stop_trajectory")

    task = fps.abort()
    assert isinstance(task, asyncio.Task)
    await task

    stop_trajectory.assert_called_once()


async def test_send_to_all(fps):
    with pytest.raises(JaegerError, match="deprecated"):
        await fps.send_to_all("GET_ID")


async def test_send_trajectory_method(fps, mocker):
    send_trajectory = mocker.patch.object(fps_module, "send_trajectory")

    await fps.send_trajectory({1: {}}, use_sync_line=False)

    send_trajectory.assert_called_once_with(fps, {1: {}}, use_sync_line=False)


# Locking


@pytest.mark.parametrize(
    "bits,axes",
    [
        (PS.COLLISION_ALPHA, "alpha"),
        (PS.COLLISION_BETA, "beta"),
        (PS.COLLISION_ALPHA | PS.COLLISION_BETA, "both"),
        (PS(0), "?"),
    ],
    ids=["alpha", "beta", "both", "none"],
)
async def test_lock_actor(fps, vpositioners, monkeypatch, bits, axes):
    actor = MagicMock()
    monkeypatch.setattr(jaeger, "actor_instance", actor)

    vpositioners[1].status |= bits
    vpositioners[1].position = (10.0, 20.0)
    await fps.update_position()

    with pytest.warns(JaegerUserWarning, match="Locking the FPS"):
        await fps.lock(by=[1], snapshot=False)

    actor.write.assert_called_once_with(
        "e",
        {
            "locked": True,
            "locked_by": [1],
            "locked_axes": axes,
            "locked_alpha": pytest.approx(10.0),
            "locked_beta": pytest.approx(20.0),
        },
    )


async def test_lock_no_by(fps, monkeypatch, mocker):
    actor = MagicMock()
    monkeypatch.setattr(jaeger, "actor_instance", actor)
    stop_trajectory = mocker.spy(fps, "stop_trajectory")

    await fps.lock(stop_trajectories=False, do_warn=False, snapshot=False)

    stop_trajectory.assert_not_called()
    assert actor.write.call_args.args[1]["locked_alpha"] == -999.0


async def test_lock_snapshot_highlight(fps, mocker):
    save_snapshot = mocker.patch.object(fps, "save_snapshot", return_value="a.pdf")

    with pytest.warns(JaegerUserWarning, match="Snapshot for locked FPS: a.pdf"):
        await fps.lock(by=[2], do_warn=False)

    save_snapshot.assert_called_once_with(highlight=2)


# Report status and snapshots


async def test_report_status(fps, monkeypatch):
    status = await fps.report_status()

    assert set(status["positioners"]) == {1, 2, 3, 4, 5}
    assert status["positioners"][1]["firmware"] == "10.11.12"
    assert status["positioners"][1]["position"] == [0.0, 0.0]
    assert "devices" not in status  # The virtual bus does not have devices.
    assert isinstance(status["ieb"], dict)

    monkeypatch.setattr(fps.ieb, "disabled", True)
    assert (await fps.report_status())["ieb"] is False

    monkeypatch.setattr(fps, "ieb", None)
    assert (await fps.report_status())["ieb"] is False

    monkeypatch.setattr(
        fps.can, "device_status", {0: {"name": "CAN@net"}}, raising=False
    )
    assert (await fps.report_status())["devices"] == {0: {"name": "CAN@net"}}


async def test_save_snapshot(fps, monkeypatch, tmp_path, mocker):
    import jaeger.kaiju

    monkeypatch.setitem(config["fps"], "snapshot_path", str(tmp_path))

    async def _get_snapshot(path, **kwargs):
        pathlib.Path(path).touch()
        return True

    get_snapshot = mocker.patch.object(
        jaeger.kaiju,
        "get_snapshot",
        side_effect=_get_snapshot,
    )

    actor = MagicMock()
    monkeypatch.setattr(jaeger, "actor_instance", actor)

    path1 = await fps.save_snapshot(highlight=1)
    path2 = await fps.save_snapshot(write_to_actor=False)

    assert isinstance(path1, str) and isinstance(path2, str)
    assert path1.endswith("_0001.pdf")
    assert path2.endswith("_0002.pdf")
    assert os.path.dirname(path1).startswith(str(tmp_path))

    assert get_snapshot.call_args_list[0].kwargs["fps"] is fps
    assert get_snapshot.call_args_list[0].kwargs["highlight"] == 1

    actor.write.assert_called_once_with("i", {"snapshot": path1})

    # Custom path.
    custom = tmp_path / "custom.pdf"
    assert await fps.save_snapshot(path=custom) == str(custom)


# Low temperature handling


class FakeSensor:
    def __init__(self, temperatures):
        self.temperatures = list(temperatures)
        self.done = asyncio.Event()

    async def read(self):
        if len(self.temperatures) == 0:
            self.done.set()
            raise RuntimeError("No more data.")
        return (self.temperatures.pop(0), "degC")


@pytest.fixture()
async def temperature_fps(fps, monkeypatch):
    """Cancels the FPS temperature task and makes the interval short."""

    task = fps._FPS__temperature_task
    if task:
        task.cancel()

    monkeypatch.setitem(config["low_temperature"], "interval", 1)
    monkeypatch.setitem(config["positioner"], "motor_speed", 2000)

    fps.set_status(FPSStatus.IDLE | FPSStatus.TEMPERATURE_NORMAL)

    yield fps


async def _run_temperature(fps, mocker, temperatures):
    sensor = FakeSensor(temperatures)
    mocker.patch.object(fps.ieb, "get_device", return_value=sensor)

    statuses = []
    set_status = fps.set_status

    def _set_status(status):
        statuses.append(
            (status & FPSStatus.TEMPERATURE_BITS, config["positioner"]["motor_speed"])
        )
        set_status(status)

    mocker.patch.object(fps, "set_status", side_effect=_set_status)
    send_command = mocker.patch.object(fps, "send_command", new=AsyncMock())

    task = asyncio.create_task(fps._handle_temperature())
    await asyncio.wait_for(sensor.done.wait(), 2)

    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    return statuses, send_command


async def test_handle_temperature(temperature_fps, mocker):
    fps = temperature_fps
    low_temp = config["low_temperature"]
    rpm_normal = low_temp["rpm_normal"]
    rpm_cold = low_temp["rpm_cold"]
    ht_normal = low_temp["holding_torque_normal"]
    ht_very_cold = low_temp["holding_torque_very_cold"]

    statuses, send_command = await _run_temperature(
        fps,
        mocker,
        [10, -5, -5, -15, -15, -5, 10, -15, 10],
    )

    TN = FPSStatus.TEMPERATURE_NORMAL
    TC = FPSStatus.TEMPERATURE_COLD
    TVC = FPSStatus.TEMPERATURE_VERY_COLD
    TU = FPSStatus.TEMPERATURE_UNKNOWN

    assert statuses == [
        (TN, 2000),
        (TC, rpm_cold),
        (TC, rpm_cold),
        (TVC, rpm_cold),
        (TVC, rpm_cold),
        (TC, rpm_cold),
        (TN, rpm_normal),
        (TVC, rpm_cold),
        (TN, rpm_normal),
        (TU, rpm_normal),  # Sensor fails.
    ]

    holding_currents = [
        (call.kwargs["alpha"], call.kwargs["beta"])
        for call in send_command.call_args_list
    ]

    # Very cold from cold, cold from very cold, very cold from normal (no
    # change from normal to cold) and back to normal.
    assert holding_currents == [
        tuple(ht_very_cold),
        tuple(ht_normal),
        tuple(ht_very_cold),
        tuple(ht_normal),
    ]
    assert all(
        call.args[0] == CommandID.SET_HOLDING_CURRENT
        for call in send_command.call_args_list
    )


async def test_handle_temperature_no_ieb(temperature_fps, monkeypatch, mocker):
    fps = temperature_fps
    monkeypatch.setattr(fps, "ieb", None)

    log_error = mocker.patch.object(fps_module.log, "error")

    task = asyncio.create_task(fps._handle_temperature())
    await asyncio.sleep(0.05)

    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    log_error.assert_called_once()
    assert fps.status & FPSStatus.TEMPERATURE_UNKNOWN


async def test_handle_temperature_cancel_during_read(temperature_fps, mocker):
    fps = temperature_fps

    reading = asyncio.Event()
    blocked = {"block": True}

    async def read():
        if blocked["block"]:
            reading.set()
            await asyncio.Event().wait()
        raise RuntimeError("Sensor error.")

    sensor = MagicMock()
    sensor.read = read
    mocker.patch.object(fps.ieb, "get_device", return_value=sensor)

    task = asyncio.create_task(fps._handle_temperature())

    try:
        await asyncio.wait_for(reading.wait(), 1)
        task.cancel()

        await asyncio.wait({task}, timeout=0.2)
        assert task.done()

    finally:
        # Make sure the task is cancelled while sleeping.
        blocked["block"] = False
        while not task.done():
            reading.clear()
            await asyncio.sleep(0.005)
            task.cancel()
            await asyncio.wait({task}, timeout=0.05)


# Shutdown


class _ShutdownAsyncio:
    """Proxy for the asyncio module used to test `.FPS.shutdown`."""

    def __init__(self, tasks):
        self.tasks = tasks
        self.loop = MagicMock()

    def __getattr__(self, name):
        return getattr(asyncio, name)

    def all_tasks(self, loop=None):
        return set(self.tasks)

    def get_running_loop(self):
        return self.loop

    def current_task(self, loop=None):
        return asyncio.current_task()


@pytest.mark.parametrize("bootloader", [False, True])
async def test_shutdown(fps, monkeypatch, mocker, bootloader):
    if bootloader:
        fps[1].firmware = "10.80.12"

    other_task = asyncio.create_task(asyncio.sleep(100))
    proxy = _ShutdownAsyncio([other_task, asyncio.current_task()])
    monkeypatch.setattr(fps_module, "asyncio", proxy)

    stop_trajectory = mocker.patch.object(fps, "stop_trajectory")
    pollers_stop = mocker.patch.object(fps.pollers, "stop")

    await fps.shutdown()

    assert other_task.cancelled()
    proxy.loop.stop.assert_called_once()
    pollers_stop.assert_called_once()

    if bootloader:
        stop_trajectory.assert_not_called()
    else:
        stop_trajectory.assert_called_once()

    # The instance has been discarded.
    assert VirtualFPS not in fps_module._FPS_INSTANCES
