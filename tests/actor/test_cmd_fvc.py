#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_cmd_fvc.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

# Tests for the fvc actor commands. The FVC exposures and image processing
# are mocked; the FVC class itself is tested in tests/test_fvc.py.

from __future__ import annotations

import asyncio
import pathlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from typing import Any

import pandas
import pytest
import pytest_mock

from drift import DriftError

import jaeger
from jaeger.exceptions import FVCError
from jaeger.fvc import FVC, NoLightInImage


pytestmark = [pytest.mark.usefixtures("vpositioners")]


class FakeSendCommand:
    """Replaces ``actor.send_command`` and records the commands sent."""

    def __init__(self):
        self.commands: list[str] = []
        self.fail: list[str] = []
        self.axis_state = "Halted"

    async def __call__(self, target: str, command_string: str, *args, **kwargs):
        full_command = f"{target} {command_string}"
        self.commands.append(full_command)

        replies = {"AxisCmdState": ["Halted", "Halted", self.axis_state]}

        command = MagicMock()
        command.status.did_fail = any(fail in full_command for fail in self.fail)
        command.replies.get.side_effect = lambda key: replies[key]

        return command


@pytest.fixture()
def send_command(actor, mocker: pytest_mock.MockerFixture):
    fake = FakeSendCommand()
    mocker.patch.object(actor, "send_command", new=fake)

    yield fake


class MockFVC(SimpleNamespace):
    """Holds the mocks for the FVC methods."""

    expose: MagicMock
    process_fvc_image: MagicMock
    calculate_offsets: MagicMock
    apply_correction: MagicMock
    update_ieb_info: MagicMock
    write_proc_image: MagicMock
    write_summary_F: MagicMock

    # Values of fitrms and perc_90 (in mm) for each iteration.
    rms: list[float]
    perc_90: list[float]
    process_error: list[Exception | None]
    process_kwargs: list[dict[str, Any]]


@pytest.fixture()
def mock_fvc(mocker: pytest_mock.MockerFixture, tmp_path: pathlib.Path):
    """Mocks the FVC exposures, processing, and corrections."""

    mock = MockFVC(rms=[], perc_90=[], process_error=[], process_kwargs=[])

    async def expose(self: FVC, exposure_time: float = 5.0, stack: int = 1, **_):
        n_exposure = mock.expose.call_count
        return tmp_path / f"fimg-fvc1n-{n_exposure:04d}.fits"

    def process_fvc_image(self: FVC, path, positioner_coords, **kwargs):
        mock.process_kwargs.append(kwargs)

        idx = len(mock.process_kwargs) - 1
        if idx < len(mock.process_error) and mock.process_error[idx] is not None:
            raise mock.process_error[idx]  # type: ignore

        self.fitrms = mock.rms[idx] if idx < len(mock.rms) else 0.1
        self.perc_90 = mock.perc_90[idx] if idx < len(mock.perc_90) else 0.1
        self.fvc_percent_reached = 50.0
        self.proc_hdu = MagicMock()

        return (self.proc_hdu, MagicMock(), None)

    def patch(name: str, **kwargs):
        return mocker.patch.object(FVC, name, autospec=True, **kwargs)

    mock.expose = patch("expose", side_effect=expose)
    mock.process_fvc_image = patch("process_fvc_image", side_effect=process_fvc_image)
    mock.calculate_offsets = patch("calculate_offsets")
    mock.apply_correction = patch("apply_correction")
    mock.update_ieb_info = patch("update_ieb_info")
    mock.write_proc_image = patch("write_proc_image")
    mock.write_summary_F = patch("write_summary_F")

    yield mock


@pytest.fixture()
def configuration(actor):
    """Sets a fake configuration in the FPS."""

    actor.fps.configuration = MagicMock()

    yield actor.fps.configuration

    actor.fps._configuration = None


def get_texts(actor, flag: str | None = None, key: str = "text") -> list[str]:
    """Returns the values of a keyword in the actor replies."""

    return [
        str(reply[key]).strip('"')
        for reply in actor.mock_replies
        if key in reply and (flag is None or reply.flag == flag)
    ]


async def test_expose(actor, mocker: pytest_mock.MockerFixture):
    expose = mocker.patch.object(
        FVC,
        "expose",
        return_value=pathlib.Path("/data/fcam/fimg-fvc1n-0001.fits"),
    )

    command = await actor.invoke_mock_command("fvc expose 2")

    assert command.status.did_succeed
    expose.assert_called_once_with(exposure_time=2.0)
    assert "/data/fcam/fimg-fvc1n-0001.fits" in get_texts(actor, key="fvc_filename")[0]


async def test_expose_default_time(actor, mocker: pytest_mock.MockerFixture):
    expose = mocker.patch.object(FVC, "expose", return_value=pathlib.Path("a.fits"))

    command = await actor.invoke_mock_command("fvc expose")

    assert command.status.did_succeed
    exposure_time = jaeger.config["fvc"]["exposure_time"]
    expose.assert_called_once_with(exposure_time=exposure_time)


async def test_expose_fails(actor, mocker: pytest_mock.MockerFixture):
    mocker.patch.object(FVC, "expose", side_effect=FVCError("Exposure failed"))

    command = await actor.invoke_mock_command("fvc expose 2")

    assert command.status.did_fail
    assert "Exposure failed" in get_texts(actor, key="error")[0]


async def test_loop_no_configuration(actor, send_command, mock_fvc):
    command = await actor.invoke_mock_command("fvc loop")

    assert command.status.did_fail
    assert any("Configuration not loaded" in t for t in get_texts(actor, "e", "error"))

    mock_fvc.expose.assert_not_called()


async def test_loop_reaches_target(
    actor,
    send_command: FakeSendCommand,
    mock_fvc: MockFVC,
    configuration,
):
    # The first iteration does not reach the target, the second one does.
    mock_fvc.rms = [0.1, 0.02]
    mock_fvc.perc_90 = [0.1, 0.02]

    command = await actor.invoke_mock_command(
        "fvc loop --fbi-level 5 --exposure-time 3 --stack 2 -k 0.5 -m 2 "
        "--polids 0,1,2 --centroid-method sep --rotator-reference-angle 120"
    )
    await asyncio.sleep(0.01)  # Allow the write tasks to run.

    assert command.status.did_succeed

    assert send_command.commands == [
        "keys getFor=tcc AxisCmdState",
        "jaeger ieb fbi led1 led2 5.0",
        "jaeger ieb fbi led1 led2 0",
    ]

    assert mock_fvc.expose.call_count == 2
    assert mock_fvc.expose.call_args.kwargs == {"exposure_time": 3.0, "stack": 2}

    process_kwargs = mock_fvc.process_kwargs[0]
    assert process_kwargs["configuration"] is configuration
    assert process_kwargs["polids"] == [0, 1, 2]
    assert process_kwargs["centroid_method"] == "sep"
    assert process_kwargs["rot_ref_angle"] == 120.0

    assert mock_fvc.calculate_offsets.call_count == 2
    assert mock_fvc.calculate_offsets.call_args.kwargs == {
        "k": 0.5,
        "max_correction": 2.0,
    }

    # Correction only applied in the first iteration.
    assert mock_fvc.apply_correction.call_count == 1

    assert mock_fvc.write_proc_image.call_count == 2
    proc_path = mock_fvc.write_proc_image.call_args.args[1]
    assert proc_path.name == "proc-fimg-fvc1n-0002.fits"

    mock_fvc.write_summary_F.assert_called_once()

    assert get_texts(actor, key="fvc_rms") == ["100.0", "20.0"]
    assert get_texts(actor, key="fvc_deltarms") == ["80.0"]
    assert any("Target 90% percentile reached" in t for t in get_texts(actor))


async def test_loop_max_iterations(
    actor,
    send_command: FakeSendCommand,
    mock_fvc: MockFVC,
    configuration,
):
    command = await actor.invoke_mock_command("fvc loop --max-iterations 3")

    # The target is never reached so the loop fails.
    assert command.status.did_fail

    assert mock_fvc.expose.call_count == 3

    # Correction not applied during the last iteration.
    assert mock_fvc.apply_correction.call_count == 2

    assert any("Maximum number of iterations" in t for t in get_texts(actor, "w"))
    assert "jaeger ieb fbi led1 led2 0" in send_command.commands


async def test_loop_one(
    actor,
    send_command: FakeSendCommand,
    mock_fvc: MockFVC,
    configuration,
):
    command = await actor.invoke_mock_command("fvc loop --one")

    # Target not reached.
    assert command.status.did_fail

    assert mock_fvc.expose.call_count == 1
    assert mock_fvc.apply_correction.call_count == 1

    warnings = get_texts(actor, "w")
    assert any("One correction will be applied" in t for t in warnings)
    assert any("Cancelling FVC loop after one iteration" in t for t in warnings)


async def test_loop_no_apply(
    actor,
    send_command: FakeSendCommand,
    mock_fvc: MockFVC,
    configuration,
):
    command = await actor.invoke_mock_command("fvc loop --no-apply")

    assert command.status.did_succeed

    assert mock_fvc.expose.call_count == 1
    mock_fvc.apply_correction.assert_not_called()


async def test_loop_invalid_polids(
    actor,
    send_command: FakeSendCommand,
    mock_fvc: MockFVC,
    configuration,
):
    mock_fvc.perc_90 = [0.001]

    command = await actor.invoke_mock_command("fvc loop --polids 1,a")

    assert command.status.did_succeed
    assert mock_fvc.process_kwargs[0]["polids"] is None
    assert any("Failed parsing ZB polynomials" in t for t in get_texts(actor, "w"))


async def test_loop_rotator_not_halted(
    actor,
    send_command: FakeSendCommand,
    mock_fvc: MockFVC,
    configuration,
):
    send_command.axis_state = "Tracking"

    command = await actor.invoke_mock_command("fvc loop")

    assert command.status.did_fail
    assert any("rotator is Tracking" in t for t in get_texts(actor, "e", "error"))
    mock_fvc.expose.assert_not_called()


async def test_loop_rotator_status_fails(
    actor,
    send_command: FakeSendCommand,
    mock_fvc: MockFVC,
    configuration,
):
    send_command.fail = ["AxisCmdState"]
    mock_fvc.perc_90 = [0.001]

    command = await actor.invoke_mock_command("fvc loop")

    assert command.status.did_succeed
    assert any("Cannot check the status" in t for t in get_texts(actor, "w"))


async def test_loop_no_check_rotator(
    actor,
    send_command: FakeSendCommand,
    mock_fvc: MockFVC,
    configuration,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setitem(jaeger.config["fvc"], "check_rotator", False)
    mock_fvc.perc_90 = [0.001]

    command = await actor.invoke_mock_command("fvc loop")

    assert command.status.did_succeed
    assert not any("AxisCmdState" in cmd for cmd in send_command.commands)


async def test_loop_no_light_retries(
    actor,
    send_command: FakeSendCommand,
    mock_fvc: MockFVC,
    configuration,
):
    mock_fvc.process_error = [NoLightInImage("No light"), None]
    mock_fvc.rms = [0.1, 0.001]
    mock_fvc.perc_90 = [0.1, 0.001]

    command = await actor.invoke_mock_command("fvc loop")

    assert command.status.did_succeed
    assert mock_fvc.expose.call_count == 2
    assert any("Retrying" in t for t in get_texts(actor, "w"))

    # The processed image is not saved for the failed iteration.
    assert any("Cannot write processed image" in t for t in get_texts(actor, "w"))


async def test_loop_no_light_no_retries_left(
    actor,
    send_command: FakeSendCommand,
    mock_fvc: MockFVC,
    configuration,
):
    mock_fvc.process_error = [NoLightInImage("No light")] * 3

    command = await actor.invoke_mock_command("fvc loop")

    assert command.status.did_fail
    assert mock_fvc.expose.call_count == 3
    assert any("No retries left" in t for t in get_texts(actor, "e", "error"))


async def test_loop_processing_fails(
    actor,
    send_command: FakeSendCommand,
    mock_fvc: MockFVC,
    configuration,
):
    mock_fvc.calculate_offsets.side_effect = FVCError("Offsets failed")

    command = await actor.invoke_mock_command("fvc loop")
    await asyncio.sleep(0.01)

    assert command.status.did_fail
    assert any("Offsets failed" in t for t in get_texts(actor, key="error"))

    # The confSummaryF file is not written but the processed image is.
    mock_fvc.write_summary_F.assert_not_called()
    mock_fvc.write_proc_image.assert_called_once()

    assert send_command.commands[-1] == "jaeger ieb fbi led1 led2 0"


async def test_status(actor, mocker: pytest_mock.MockerFixture):
    data = {
        "fvc_temperature": {
            "RTD1": (20.123, "degC"),
            "RTD2": (-5.06, "degC"),
            "RTD3": (1, "degC"),
        },
        "fvc_power_nuc": {"NUC": ("closed", None)},
        "fvc_power_camera": {"FVC": ("open", None)},
        "fvc_led": {"LED1": (3.33, "percent")},
    }

    fvc_ieb = MagicMock()
    fvc_ieb.get_categories.return_value = list(data)
    fvc_ieb.read_category = AsyncMock(side_effect=lambda category: data[category])

    mocker.patch("jaeger.actor.commands.fvc.FVC_IEB.create", return_value=fvc_ieb)

    command = await actor.invoke_mock_command("fvc status")

    assert command.status.did_succeed

    reply = actor.mock_replies[-1]
    assert reply["fvc_temperature"] == "20.1,-5.1,1"
    assert reply["fvc_power_nuc"] == "T"
    assert reply["fvc_power_camera"] == "F"
    assert reply["fvc_led"] == "3.3"


async def test_status_fails(actor, mocker: pytest_mock.MockerFixture):
    fvc_ieb = MagicMock()
    fvc_ieb.get_categories.return_value = ["temperature"]
    fvc_ieb.read_category = AsyncMock(side_effect=DriftError("failed"))

    mocker.patch("jaeger.actor.commands.fvc.FVC_IEB.create", return_value=fvc_ieb)

    command = await actor.invoke_mock_command("fvc status")

    assert command.status.did_fail
    assert "FVC IEB is unavailable" in get_texts(actor, key="error")[0]


@pytest.fixture()
def fvc_ieb_device(mocker: pytest_mock.MockerFixture):
    """Mocks the FVC IEB and returns the mocked device."""

    device = MagicMock()
    device.open = AsyncMock()
    device.close = AsyncMock()
    device.write = AsyncMock()

    fvc_ieb = MagicMock()
    fvc_ieb.get_device.return_value = device

    mocker.patch("jaeger.actor.commands.fvc.FVC_IEB.create", return_value=fvc_ieb)

    yield device


@pytest.mark.parametrize(
    "command_name,device_name",
    [("camera", "FVC"), ("nuc", "NUC")],
)
@pytest.mark.parametrize("mode", ["on", "off"])
async def test_power(
    actor,
    send_command: FakeSendCommand,
    fvc_ieb_device: MagicMock,
    command_name: str,
    device_name: str,
    mode: str,
):
    command = await actor.invoke_mock_command(f"fvc {command_name} {mode}")

    assert command.status.did_succeed

    if mode == "on":
        fvc_ieb_device.close.assert_called_once()
    else:
        fvc_ieb_device.open.assert_called_once()

    assert f"{device_name} is now {mode}." in get_texts(actor)
    assert send_command.commands == ["jaeger fvc status"]


async def test_power_fails(
    actor,
    send_command: FakeSendCommand,
    fvc_ieb_device: MagicMock,
):
    fvc_ieb_device.close.side_effect = DriftError("failed")

    command = await actor.invoke_mock_command("fvc camera on")

    assert command.status.did_fail
    assert "Failed to turn FVC on." in get_texts(actor, key="error")[0]


async def test_led(
    actor,
    send_command: FakeSendCommand,
    fvc_ieb_device: MagicMock,
):
    command = await actor.invoke_mock_command("fvc led 50")

    assert command.status.did_succeed
    fvc_ieb_device.write.assert_called_once_with(32 * int(1023 * 0.5))
    assert send_command.commands == ["jaeger fvc status"]


@pytest.fixture()
def mock_snapshot(actor, mocker: pytest_mock.MockerFixture):
    """Mocks the FVC loop and the FPS snapshot."""

    mocker.patch(
        "jaeger.actor.commands.fvc.ManualConfiguration.create_from_positions",
        return_value=MagicMock(),
    )

    save_snapshot = mocker.patch.object(actor.fps, "save_snapshot")

    take_fvc_loop = mocker.patch("jaeger.actor.commands.fvc.take_fvc_loop")

    yield SimpleNamespace(take_fvc_loop=take_fvc_loop, save_snapshot=save_snapshot)


async def test_snapshot(actor, mock_snapshot: SimpleNamespace):
    fps = actor.fps

    # Prevent the pollers from updating the positions.
    await fps.pollers.stop()

    for pid in fps:
        fps[pid].alpha = 10.0
        fps[pid].beta = 170.0
    fps[3].alpha = None

    ptm = pandas.DataFrame(
        {
            "positionerID": [1, 2, 3, 4, 5],
            "alphaMeas": [10.1, 30.0, 10.0, 10.0, 9.9],
            "betaMeas": [170.0, 170.0, 170.0, 160.0, 170.1],
        }
    )

    result = MagicMock()
    result.fvc_transform.positionerTableMeas = ptm
    mock_snapshot.take_fvc_loop.return_value = result

    command = await actor.invoke_mock_command("fvc snapshot")

    assert command.status.did_succeed

    assert mock_snapshot.take_fvc_loop.call_args.kwargs["apply"] is False
    assert mock_snapshot.take_fvc_loop.call_args.kwargs["no_write_summary"] is True

    mock_snapshot.save_snapshot.assert_called_once()
    kwargs = mock_snapshot.save_snapshot.call_args.kwargs
    assert kwargs["positions"][2] == {"alpha": 30.0, "beta": 170.0}
    assert sorted(kwargs["highlight"]) == [2, 3, 4]

    warnings = get_texts(actor, "w")
    assert any("Positioner 2 is off by more than" in t for t in warnings)
    assert any("Positioner 3 position is unknown" in t for t in warnings)


@pytest.mark.parametrize("result", [False, "no_transform", "no_table"])
async def test_snapshot_fails(
    actor,
    mock_snapshot: SimpleNamespace,
    result: Any,
):
    if result == "no_transform":
        result = MagicMock(fvc_transform=None)
    elif result == "no_table":
        result = MagicMock()
        result.fvc_transform.positionerTableMeas = None

    mock_snapshot.take_fvc_loop.return_value = result

    command = await actor.invoke_mock_command("fvc snapshot")

    assert command.status.did_fail
    mock_snapshot.save_snapshot.assert_not_called()


async def test_snapshot_no_light(actor, mock_snapshot: SimpleNamespace):
    mock_snapshot.take_fvc_loop.side_effect = NoLightInImage("No light")

    command = await actor.invoke_mock_command("fvc snapshot")

    assert command.status.did_fail
    assert any("No light detected" in t for t in get_texts(actor, "e", "error"))

    # No retries for the snapshot.
    assert mock_snapshot.take_fvc_loop.call_count == 1


async def test_create_logged_task_logs_exception(mocker: pytest_mock.MockerFixture):
    from jaeger.actor.commands.fvc import _create_logged_task

    async def fail():
        raise ValueError("boom")

    async def ok():
        return 1

    mock_log = mocker.patch("jaeger.actor.commands.fvc.log")

    task = _create_logged_task(fail())
    await asyncio.wait([task])
    await asyncio.sleep(0)
    mock_log.error.assert_called_once()
    assert "boom" in mock_log.error.call_args.args[0]

    assert await _create_logged_task(ok()) == 1

    task = _create_logged_task(asyncio.sleep(10))
    task.cancel()
    await asyncio.wait([task])
