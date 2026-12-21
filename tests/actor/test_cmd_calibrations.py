#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_cmd_calibrations.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

# Tests for the calibrations actor commands. The positionerTable is replaced with
# a temporary copy so that the fps_calibrations files are never modified.

from __future__ import annotations

import asyncio
import importlib
import pathlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas
import polars
import pytest
import pytest_mock

from coordio.defaults import calibration

from jaeger.actor.commands.calibrations import _take_fvc_image
from jaeger.fvc import FVC
from jaeger.target.tools import get_wok_data


# jaeger.actor.actor shadows the jaeger.actor package attributes.
calibrations_module = importlib.import_module("jaeger.actor.commands.calibrations")


pytestmark = [pytest.mark.usefixtures("vpositioners")]


ALPHA_OFFSETS = {1: 0.5, 2: -0.5, 3: 1.0, 4: 0.0, 5: 2.0}
BETA_OFFSETS = {1: 0.1, 2: 0.2, 3: -0.3, 4: 0.0, 5: 0.5}


class FakeSendCommand:
    """Replaces ``actor.send_command`` and records the commands sent."""

    def __init__(self):
        self.commands: list[str] = []
        self.fail: list[str] = []

    async def __call__(self, target: str, command_string: str, *args, **kwargs):
        full_command = f"{target} {command_string}"
        self.commands.append(full_command)

        command = MagicMock()
        command.status.did_fail = any(fail in full_command for fail in self.fail)

        return command


@pytest.fixture()
def send_command(actor, mocker: pytest_mock.MockerFixture):
    fake = FakeSendCommand()
    mocker.patch.object(actor, "send_command", new=fake)

    yield fake


@pytest.fixture()
def positioner_table(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path):
    """Replaces the positionerTable with a table for the virtual positioners."""

    table = pandas.DataFrame(
        {
            "site": ["APO"] * 5,
            "holeID": [f"R0C{pid}" for pid in range(1, 6)],
            "positionerID": list(range(1, 6)),
            "alphaOffset": [ALPHA_OFFSETS[pid] for pid in range(1, 6)],
            "betaOffset": [BETA_OFFSETS[pid] for pid in range(1, 6)],
        }
    ).set_index(["site", "holeID"])

    path = tmp_path / "positionerTable.csv"
    table.reset_index().to_csv(path)

    monkeypatch.setattr(calibration, "positionerTable", table)
    monkeypatch.setattr(calibration, "positionerTableFile", path, raising=False)

    yield path

    # reset_offsets clears the cache after reloading the positionerTable.
    get_wok_data.cache_clear()


@pytest.fixture()
def flash(actor, vpositioners, mocker: pytest_mock.MockerFixture):
    """Mocks setting the positions of the virtual positioners."""

    # Do not wait after flashing each positioner.
    mocker.patch.object(
        calibrations_module,
        "asyncio",
        SimpleNamespace(sleep=AsyncMock()),
    )

    mocker.patch(
        "jaeger.actor.commands.calibrations.ManualConfiguration.create_from_positions",
        return_value=MagicMock(),
    )

    for vpositioner in vpositioners.values():
        vpositioner.position = (10.0, 20.0)

    mocks = {}
    for pid, positioner in actor.fps.positioners.items():

        async def set_position(alpha: float, beta: float, pid=pid):
            vpositioners[pid].position = (alpha, beta)
            return True

        mocks[pid] = mocker.patch.object(
            positioner,
            "set_position",
            side_effect=set_position,
        )

    yield mocks


def read_offsets(path: pathlib.Path):
    table = pandas.read_csv(path, index_col=0)
    return table.set_index("positionerID")[["alphaOffset", "betaOffset"]]


def get_texts(actor, flag: str | None = None, key: str = "text") -> list[str]:
    """Returns the values of a keyword in the actor replies."""

    return [
        str(reply[key]).strip('"')
        for reply in actor.mock_replies
        if key in reply and (flag is None or reply.flag == flag)
    ]


async def test_reset_offsets(actor, positioner_table: pathlib.Path, flash: dict):
    command = await actor.invoke_mock_command("calibrations reset-offsets 1 3")

    assert command.status.did_succeed

    flash[1].assert_called_once()
    assert flash[1].call_args.args == pytest.approx((10.5, 20.1), abs=1e-5)
    flash[3].assert_called_once()
    assert flash[3].call_args.args == pytest.approx((11.0, 19.7), abs=1e-5)
    flash[2].assert_not_called()

    assert actor.fps[1].alpha == pytest.approx(10.5)
    assert actor.fps[3].beta == pytest.approx(19.7)

    offsets = read_offsets(positioner_table)
    assert offsets.loc[1].tolist() == [0.0, 0.0]
    assert offsets.loc[3].tolist() == [0.0, 0.0]
    assert offsets.loc[2].tolist() == [-0.5, 0.2]

    assert "All positioner offsets have been reset." in get_texts(actor)


async def test_reset_offsets_all(actor, positioner_table: pathlib.Path, flash: dict):
    command = await actor.invoke_mock_command("calibrations reset-offsets")

    assert command.status.did_succeed

    for mock in flash.values():
        mock.assert_called_once()

    offsets = read_offsets(positioner_table)
    assert (offsets.to_numpy() == 0).all()


async def test_reset_offsets_set_position_fails(
    actor,
    positioner_table: pathlib.Path,
    flash: dict,
):
    flash[2].side_effect = None
    flash[2].return_value = False

    command = await actor.invoke_mock_command("calibrations reset-offsets 2")

    assert command.status.did_fail
    assert "Failed to set position for positioner 2" in get_texts(actor, key="error")[0]

    # The offsets are not reset.
    assert read_offsets(positioner_table).loc[2].tolist() == [-0.5, 0.2]


async def test_reset_offsets_position_not_updated(
    actor,
    positioner_table: pathlib.Path,
    flash: dict,
):
    # The positioner reports success but the position does not change.
    flash[2].side_effect = None
    flash[2].return_value = True

    command = await actor.invoke_mock_command("calibrations reset-offsets 2")

    assert command.status.did_fail
    assert "Failed to set position for positioner 2" in get_texts(actor, key="error")[0]


@pytest.mark.xfail(
    reason="reset_offsets (calibrations.py:125-127) checks 'not positioner.alpha' "
    "and 'not positioner.beta', so a valid new position of 0 degrees is "
    "treated as a failure to set the position.",
    strict=True,
)
async def test_reset_offsets_zero_position(
    actor,
    vpositioners,
    positioner_table: pathlib.Path,
    flash: dict,
):
    # The new alpha position will be 10.0 - 10.0 = 0.0.
    table = calibration.positionerTable.copy()
    table.loc[("APO", "R0C1"), "alphaOffset"] = -10.0
    calibration.positionerTable = table

    command = await actor.invoke_mock_command("calibrations reset-offsets 1")

    assert command.status.did_succeed
    assert vpositioners[1].position == (0.0, 20.1)


async def test_reset_offsets_positioner_not_in_table(
    actor,
    positioner_table: pathlib.Path,
    flash: dict,
):
    table = calibration.positionerTable
    calibration.positionerTable = table.query("positionerID != 4")

    command = await actor.invoke_mock_command("calibrations reset-offsets 4")

    assert command.status.did_fail
    assert "Positioner 4 not found" in get_texts(actor, key="error")[0]


async def test_reset_offsets_no_positioner_table_file(
    actor,
    positioner_table: pathlib.Path,
    flash: dict,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delattr(calibration, "positionerTableFile")

    command = await actor.invoke_mock_command("calibrations reset-offsets 1")

    assert command.status.did_fail
    assert "cannot be found" in get_texts(actor, key="error")[0]


def _metrology(xwok: list[float]):
    return polars.DataFrame(
        {
            "positioner_id": [1, 3],
            "xwok_report_metrology": xwok,
            "ywok_report_metrology": [0.0, 0.0],
        }
    )


@pytest.fixture()
def take_fvc_image(mocker: pytest_mock.MockerFixture):
    yield mocker.patch.object(calibrations_module, "_take_fvc_image")


async def _wait_for_calls(mock: MagicMock, n_calls: int, timeout: float = 5):
    """Waits until a mock has been called a number of times."""

    async def _wait():
        while mock.call_count < n_calls:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_wait(), timeout)
    await asyncio.sleep(0.05)


async def test_reset_offsets_take_fvc_images(
    actor,
    positioner_table: pathlib.Path,
    flash: dict,
    take_fvc_image: MagicMock,
):
    # Positioner 3 has moved between the before and after images.
    take_fvc_image.side_effect = [
        _metrology([10.0, 20.0]),
        _metrology([10.001, 20.1]),
    ]

    actor.invoke_mock_command("calibrations reset-offsets --take-fvc-images 1 3")
    await _wait_for_calls(take_fvc_image, 2)

    # The positionerTable is reloaded from the updated file.
    assert calibration.positionerTable.loc[("APO", "R0C1"), "alphaOffset"] == 0.0
    assert take_fvc_image.call_args.kwargs["positioner_table"] is not None

    errors = get_texts(actor, "e", "error")
    assert errors == ["Positioner 3 has different wok positions."]


@pytest.mark.xfail(
    reason="reset_offsets with --take-fvc-images (calibrations.py:166-182) never "
    "calls command.finish() or command.fail() after comparing the before and "
    "after FVC images, so the command never completes.",
    strict=True,
)
async def test_reset_offsets_take_fvc_images_finishes(
    actor,
    positioner_table: pathlib.Path,
    flash: dict,
    take_fvc_image: MagicMock,
):
    take_fvc_image.side_effect = [_metrology([10.0, 20.0]), _metrology([10.0, 20.0])]

    command = await asyncio.wait_for(
        actor.invoke_mock_command("calibrations reset-offsets --take-fvc-images 1"),
        2,
    )

    assert command.status.did_succeed


@pytest.mark.parametrize("n_fail", [1, 2])
async def test_reset_offsets_take_fvc_images_fails(
    actor,
    positioner_table: pathlib.Path,
    flash: dict,
    take_fvc_image: MagicMock,
    n_fail: int,
):
    if n_fail == 1:
        take_fvc_image.side_effect = RuntimeError("Exposure failed")
    else:
        take_fvc_image.side_effect = [_metrology([10.0, 20.0]), RuntimeError("Bad")]

    command = await actor.invoke_mock_command(
        "calibrations reset-offsets --take-fvc-images 1"
    )

    assert command.status.did_fail
    assert "Failed to take FVC images" in get_texts(actor, key="error")[0]

    if n_fail == 1:
        flash[1].assert_not_called()
    else:
        flash[1].assert_called_once()


@pytest.fixture()
def mock_fvc(mocker: pytest_mock.MockerFixture, tmp_path: pathlib.Path):
    fibre_data = polars.DataFrame(
        {
            "positioner_id": [1, 1, 2, 2],
            "fibre_type": ["Metrology", "APOGEE", "Metrology", "BOSS"],
        }
    )

    expose = mocker.patch.object(
        FVC,
        "expose",
        return_value=tmp_path / "fimg-fvc1n-0001.fits",
    )

    process = mocker.patch.object(
        FVC,
        "process_fvc_image",
        return_value=(MagicMock(), fibre_data, None),
    )

    yield SimpleNamespace(expose=expose, process_fvc_image=process)


async def test_take_fvc_image(
    command,
    send_command: FakeSendCommand,
    mock_fvc: SimpleNamespace,
):
    fps = command.actor.fps
    positioner_table = pandas.DataFrame({"positionerID": [1, 2]})

    metrology = await _take_fvc_image(command, fps, positioner_table=positioner_table)

    assert metrology["fibre_type"].to_list() == ["Metrology", "Metrology"]

    assert send_command.commands == [
        "jaeger ieb fbi led1 led2 9",
        "jaeger ieb fbi led1 led2 0",
    ]

    mock_fvc.expose.assert_called_once_with(exposure_time=5)

    kwargs = mock_fvc.process_fvc_image.call_args.kwargs
    assert kwargs["fvc_transform_kwargs"]["positionerTable"] is positioner_table
    assert kwargs["plot"] is False


@pytest.mark.parametrize("fail", ["led2 9", "led2 0"])
async def test_take_fvc_image_led_fails(
    command,
    send_command: FakeSendCommand,
    mock_fvc: SimpleNamespace,
    fail: str,
):
    send_command.fail = [fail]

    with pytest.raises(RuntimeError, match="Failed to turn LEDs"):
        await _take_fvc_image(command, command.actor.fps)

    mock_fvc.process_fvc_image.assert_not_called()
