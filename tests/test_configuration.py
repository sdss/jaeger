#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_configuration.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

"""Tests for `.BaseConfiguration` and its subclasses, and for `.Design`.

Path generation with kaiju takes tens of seconds for a full design, so most of
these tests replace the kaiju executor functions with fast fakes. The real path
generation is tested in ``test_design.py``.

"""

from __future__ import annotations

import copy
import logging
import os
import pathlib
from unittest.mock import AsyncMock, MagicMock

import numpy
import pandas
import polars
import pytest

from coordio import ICRS
from sdssdb.peewee.sdss5db import opsdb
from sdsstools import yanny

import jaeger
import jaeger.target.configuration as configuration_mod
import jaeger.target.design as design_mod
from jaeger import config
from jaeger.exceptions import JaegerError, JaegerUserWarning, TrajectoryError
from jaeger.ieb import IEB
from jaeger.target.configuration import (
    Configuration,
    DitheredConfiguration,
    ManualConfiguration,
)
from jaeger.target.design import Design
from jaeger.target.tools import get_wok_data
from jaeger.testing import MockFPS
from jaeger.utils.database import get_database_module

from . import check_database


DESIGN_ID = 21637
FIELD_ID = 20867


# --- Fake kaiju functions --------------------------------------------------------


def _paths_from_grid(robot_grid):
    """Builds trivial to/from destination trajectories from a robot grid."""

    to_destination = {}
    from_destination = {}

    for robot in robot_grid.robotDict.values():
        alpha, beta = robot.alpha, robot.beta
        dalpha, dbeta = robot.destinationAlpha, robot.destinationBeta

        to_destination[robot.id] = {
            "alpha": [[alpha, 0.0], [dalpha, 1.0]],
            "beta": [[beta, 0.0], [dbeta, 1.0]],
        }
        from_destination[robot.id] = {
            "alpha": [[dalpha, 0.0], [alpha, 1.0]],
            "beta": [[dbeta, 0.0], [beta, 1.0]],
        }

    return to_destination, from_destination


async def fake_get_path_pair(robot_grid, **kwargs):
    """A fast replacement for `.get_path_pair_in_executor` that never fails."""

    to_destination, from_destination = _paths_from_grid(robot_grid)
    return to_destination, from_destination, False, []


async def fake_decollide(robot_grid, **kwargs):
    """Decollides by folding collided robots. Returns the folded robots."""

    alpha0, beta0 = config["kaiju"]["lattice_position"]

    folded: set[int] = set()
    for _ in range(10):
        collided = robot_grid.getCollidedRobotList()
        if len(collided) == 0:
            break
        for robot_id in collided:
            robot_grid.robotDict[robot_id].setAlphaBeta(alpha0, beta0)
            folded.add(robot_id)
    else:
        raise RuntimeError("Failed decolliding the grid.")

    return robot_grid, sorted(folded)


def make_failing_path_pair(n_fail: int, max_calls: int = 50):
    """Returns a fake path pair function that deadlocks ``n_fail`` times."""

    calls: list[int] = []

    async def _get_path_pair(robot_grid, **kwargs):
        calls.append(1)
        if len(calls) > max_calls:
            raise RuntimeError("get_path_pair called too many times.")

        to_destination, from_destination = _paths_from_grid(robot_grid)

        if len(calls) <= n_fail:
            # Pick an online robot as the deadlocked one.
            online = [r.id for r in robot_grid.robotDict.values() if not r.isOffline]
            return to_destination, from_destination, True, online[:1]

        return to_destination, from_destination, False, []

    _get_path_pair.calls = calls  # type: ignore

    return _get_path_pair


# --- Fixtures ----------------------------------------------------------------------


@pytest.fixture(autouse=True)
def disable_too_replacement(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setitem(
        jaeger.config["configuration"]["targets_of_opportunity"],
        "replace",
        False,
    )


@pytest.fixture(scope="module")
def folded_fps():
    """A module-wide folded mock FPS. Not registered as the FPS instance."""

    fps = MockFPS("APO")
    fps.discard()

    yield fps


@pytest.fixture(scope="module")
def base_design(folded_fps: MockFPS):
    """A design loaded once per module. Use `.configuration` to get a copy."""

    from sdssdb.peewee.sdss5db import database

    from . import TEST_DATABASE

    if not database.connected or database.dbname != TEST_DATABASE:
        pytest.skip("Test database not available.")

    too_config = jaeger.config["configuration"]["targets_of_opportunity"]
    replace = too_config["replace"]
    too_config["replace"] = False

    try:
        design = Design(DESIGN_ID, fps=folded_fps)
    finally:
        too_config["replace"] = replace

    yield design


@pytest.fixture()
def configuration(base_design: Design):
    """Returns a fresh copy of the configuration of the base design."""

    check_database()

    new = copy.deepcopy(base_design.configuration)
    new.robot_grid = new._initialise_grid()

    yield new


@pytest.fixture()
def fast_kaiju(monkeypatch: pytest.MonkeyPatch):
    """Replaces the kaiju executor functions with fast fakes."""

    monkeypatch.setattr(configuration_mod, "decollide_in_executor", fake_decollide)
    monkeypatch.setattr(
        configuration_mod,
        "get_path_pair_in_executor",
        fake_get_path_pair,
    )


@pytest.fixture()
def sdsscore(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path):
    """Sets ``$SDSSCORE_DIR`` and the summary files options."""

    sdsscore_dir = tmp_path / "sdsscore"

    monkeypatch.setenv("SDSSCORE_DIR", str(sdsscore_dir))
    monkeypatch.delenv("SDSSCORE_LEGACY_DIR", raising=False)
    monkeypatch.setitem(
        jaeger.config["configuration"],
        "summary_files",
        {
            "write_yanny": True,
            "write_parquet": True,
            "use_s3_bucket": False,
            "assign_skies": False,
        },
    )

    yield sdsscore_dir


def _manual_positions(
    alpha: float = 10.0,
    beta: float = 170.0,
) -> dict[int, tuple[float | None, float | None]]:
    wok_data = get_wok_data("APO")
    return {pid: (alpha, beta) for pid in wok_data["positionerID"]}


# --- BaseConfiguration -------------------------------------------------------------


def test_configuration_no_calibrations(monkeypatch: pytest.MonkeyPatch):
    positions = _manual_positions()

    monkeypatch.setattr(
        configuration_mod.calibration,
        "positionerTable",
        pandas.DataFrame(),
    )

    with pytest.raises(ValueError, match="FPS calibrations not loaded"):
        ManualConfiguration(positions, "APO", fps=MagicMock())


def test_configuration_repr(configuration: Configuration):
    assert repr(configuration) == (
        f"<Configuration (configuration_id=None design_id={DESIGN_ID})>"
    )


def test_copy_drops_robot_grid_and_command(configuration: Configuration):
    configuration.set_command(MagicMock())
    assert configuration.command is not None

    new = configuration.copy()

    assert new is not configuration
    assert new.robot_grid is None
    assert new.command is None
    assert new.design_id == DESIGN_ID
    assert new.fibre_data.equals(configuration.fibre_data)

    # The copy is independent of the original.
    new.fibre_data = new.fibre_data.with_columns(assigned=False)
    assert configuration.fibre_data["assigned"].any()


@pytest.mark.parametrize(
    "level,method",
    [
        (logging.DEBUG, "debug"),
        (logging.INFO, "info"),
        (logging.WARNING, "warning"),
        (logging.ERROR, "error"),
    ],
)
def test_log_to_command(configuration: Configuration, level: int, method: str):
    command = MagicMock()
    command.status.is_done = False
    configuration.set_command(command)

    configuration.log("test message", level=level)
    getattr(command, method).assert_called_once_with("test message")

    # Not sent if to_command=False or if the command is done.
    getattr(command, method).reset_mock()
    configuration.log("test message", level=level, to_command=False)
    command.status.is_done = True
    configuration.log("test message", level=level)
    getattr(command, method).assert_not_called()


async def test_get_temperature_no_ieb(configuration: Configuration):
    assert configuration.fps is not None
    assert configuration.fps.ieb is None

    assert (await configuration.get_temperature()) == -999.0


async def test_get_temperature_ieb(
    configuration: Configuration,
    monkeypatch: pytest.MonkeyPatch,
):
    ieb = MagicMock(spec=IEB)
    ieb.read_device = AsyncMock(return_value=[21.37, "degC"])
    monkeypatch.setattr(configuration.fps, "ieb", ieb)

    assert (await configuration.get_temperature()) == 21.4
    ieb.read_device.assert_awaited_once_with("T3")


def test_recompute_coordinates(configuration: Configuration):
    assert configuration.epoch is not None

    epoch0 = configuration.epoch
    alpha0 = configuration.fibre_data["alpha"].to_numpy().copy()

    configuration.recompute_coordinates(epoch=epoch0 + 0.1)

    assert configuration.epoch == pytest.approx(epoch0 + 0.1)

    # The positions of the assigned robots change with the epoch.
    alpha1 = configuration.fibre_data["alpha"].to_numpy()
    assigned = configuration.fibre_data["assigned"].to_numpy()
    assert not numpy.allclose(alpha0[assigned], alpha1[assigned])

    configuration.configuration_id = 1
    with pytest.raises(JaegerError, match="Cannot recompute coordinates"):
        configuration.recompute_coordinates()


async def test_get_paths_no_decollide(configuration: Configuration, fast_kaiju):
    alpha0, beta0 = config["kaiju"]["lattice_position"]

    from_destination = await configuration.get_paths(decollide=False)

    assert from_destination is configuration.from_destination
    assert configuration.trajectory_speed == config["kaiju"]["speed"]
    assert configuration.to_destination is not None
    assert len(from_destination) == 500

    fdata = configuration.fibre_data

    # Robots without a valid assigned target are reassigned and off target.
    valid_pids = fdata.filter(polars.col.assigned & polars.col.valid)["positioner_id"]
    invalid = fdata.filter(~polars.col.positioner_id.is_in(valid_pids.implode()))
    assert invalid.height > 0
    assert invalid["reassigned"].all()
    assert not invalid["on_target"].any()

    # Valid robots start the forward trajectory folded and end at their target.
    pid = valid_pids[0]
    row = fdata.filter(
        polars.col.positioner_id == pid,
        polars.col.assigned,
    ).row(0, named=True)
    assert from_destination[pid]["alpha"][0][0] == alpha0
    assert from_destination[pid]["beta"][0][0] == beta0
    assert from_destination[pid]["alpha"][-1][0] == pytest.approx(row["alpha"])
    assert from_destination[pid]["beta"][-1][0] == pytest.approx(row["beta"])

    # Nothing was decollided.
    assert not fdata["decollided"].any()

    # The robot grid has been dumped.
    dumps = list(pathlib.Path(config["fps"]["robot_grid_dumps"]).glob("*/*.json"))
    assert len(dumps) > 0


async def test_get_paths_decollide(configuration: Configuration, fast_kaiju):
    await configuration.get_paths()

    decollided = configuration._decollided
    assert len(decollided) > 0

    fdata = configuration.fibre_data
    decollided_data = fdata.filter(polars.col.positioner_id.is_in(decollided))

    assert decollided_data["decollided"].all()
    assert decollided_data["reassigned"].all()
    assert not decollided_data["on_target"].any()

    not_decollided = fdata.filter(~polars.col.positioner_id.is_in(decollided))
    assert not not_decollided["decollided"].any()


async def test_get_paths_remains_collided(
    configuration: Configuration,
    monkeypatch: pytest.MonkeyPatch,
):
    async def no_decollide(robot_grid, **kwargs):
        return robot_grid, []

    monkeypatch.setattr(configuration_mod, "decollide_in_executor", no_decollide)

    with pytest.raises(TrajectoryError, match="remains collided"):
        await configuration.get_paths()


async def test_get_paths_grid_dump_fails(
    configuration: Configuration,
    fast_kaiju,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
):
    # A file where the dump directory should be.
    (tmp_path / "dumps").write_text("")
    monkeypatch.setitem(config["fps"], "robot_grid_dumps", str(tmp_path / "dumps"))

    command = MagicMock()
    command.status.is_done = False
    configuration.set_command(command)

    # Failing to save the grid dump does not prevent generating the paths.
    await configuration.get_paths(decollide=False)

    assert configuration.from_destination is not None
    assert any(
        "Error saving grid dump" in call.args[0]
        for call in command.error.call_args_list
    )


async def test_get_paths_resolve_deadlocks(
    configuration: Configuration,
    fast_kaiju,
    monkeypatch: pytest.MonkeyPatch,
):
    get_path_pair = make_failing_path_pair(2)
    monkeypatch.setattr(configuration_mod, "get_path_pair_in_executor", get_path_pair)

    await configuration.get_paths(decollide=False)

    assert len(get_path_pair.calls) == 3  # type: ignore
    assert configuration.from_destination is not None

    # The unlocked robots are marked as decollided.
    assert len(configuration._decollided) > 0
    unlocked = configuration.fibre_data.filter(
        polars.col.positioner_id.is_in(configuration._decollided)
    )
    assert unlocked["decollided"].all()


async def test_get_paths_deadlocks_no_resolve(
    configuration: Configuration,
    fast_kaiju,
    monkeypatch: pytest.MonkeyPatch,
):
    get_path_pair = make_failing_path_pair(1)
    monkeypatch.setattr(configuration_mod, "get_path_pair_in_executor", get_path_pair)

    with pytest.raises(TrajectoryError, match="1 deadlocks were found"):
        await configuration.get_paths(decollide=False, resolve_deadlocks=False)


async def test_get_paths_deadlocks_retries_exhausted(
    configuration: Configuration,
    fast_kaiju,
    monkeypatch: pytest.MonkeyPatch,
):
    get_path_pair = make_failing_path_pair(100)
    monkeypatch.setattr(configuration_mod, "get_path_pair_in_executor", get_path_pair)

    with pytest.raises(TrajectoryError, match="retries has been exhausted"):
        await configuration.get_paths(decollide=False, n_deadlock_retries=2)

    assert len(get_path_pair.calls) == 3  # type: ignore


async def test_get_paths_deadlocks_force(
    configuration: Configuration,
    fast_kaiju,
    monkeypatch: pytest.MonkeyPatch,
):
    # The fake raises after 20 calls to prevent an infinite loop.
    get_path_pair = make_failing_path_pair(100, max_calls=20)
    monkeypatch.setattr(configuration_mod, "get_path_pair_in_executor", get_path_pair)

    from_destination = await configuration.get_paths(
        decollide=False,
        n_deadlock_retries=2,
        force=True,
    )

    assert from_destination is not None
    assert len(get_path_pair.calls) <= 3  # type: ignore


def test_update_coordinates_from_robot_grid_all(configuration: Configuration):
    configuration.update_coordinates_from_robot_grid()
    assert not configuration.fibre_data["on_target"].any()


def test_update_coordinates_from_robot_grid(configuration: Configuration):
    alpha0, beta0 = config["kaiju"]["lattice_position"]

    pid = configuration.fibre_data.filter(polars.col.assigned)[0, "positioner_id"]
    robot = configuration.robot_grid.robotDict[pid]
    robot.setAlphaBeta(alpha0, beta0)

    configuration.update_coordinates_from_robot_grid(
        positioner_ids=[pid],
        mark_decollided=True,
    )

    rows = configuration.fibre_data.filter(polars.col.positioner_id == pid)
    assert rows.height == 3
    assert (rows["alpha"] == alpha0).all()
    assert (rows["beta"] == beta0).all()
    assert rows["decollided"].all()
    assert not rows["on_target"].any()

    # The kaiju wok coordinates are set for all the fibres.
    assert configuration.fibre_data["xwok_kaiju"].is_not_null().all()


async def test_save_snapshot(
    configuration: Configuration,
    monkeypatch: pytest.MonkeyPatch,
):
    run_in_executor = AsyncMock()
    monkeypatch.setattr(configuration_mod, "run_in_executor", run_in_executor)

    path = await configuration.save_snapshot()

    assert os.path.basename(path).startswith("configuration_snapshot_")
    assert path.endswith("_-999.pdf")
    assert os.path.exists(os.path.dirname(path))

    run_in_executor.assert_awaited_once()
    assert run_in_executor.call_args.kwargs["title"] is None
    assert run_in_executor.call_args.kwargs["executor"] == "process"

    configuration.configuration_id = 1234
    configuration._decollided = [1, 2]

    path = await configuration.save_snapshot()
    assert path.endswith("_1234.pdf")
    assert run_in_executor.call_args.kwargs["title"] == "Configuration 1234"
    assert run_in_executor.call_args.kwargs["highlight"] == [1, 2]


# --- Database --------------------------------------------------------------------


def test_write_to_database_replace(configuration: Configuration):
    assert configuration.ingested is False

    configuration.write_to_database()
    configuration_id = configuration.configuration_id

    assert configuration_id is not None
    assert configuration.ingested is True

    with pytest.raises(JaegerError, match="Use replace=True"):
        configuration.write_to_database()

    configuration.write_to_database(replace=True)

    new_id = configuration.configuration_id
    assert new_id is not None and new_id != configuration_id
    assert configuration.ingested

    Conf = opsdb.Configuration
    A2F = opsdb.AssignmentToFocal

    assert not Conf.select().where(Conf.configuration_id == configuration_id).exists()
    db_conf = Conf.get_by_id(new_id)
    assert db_conf.design_id == DESIGN_ID
    assert db_conf.epoch == pytest.approx(configuration.epoch)

    a2f = A2F.select().where(A2F.configuration_id == new_id)
    assert a2f.count() == 1500
    assert A2F.select().where(A2F.configuration_id == configuration_id).count() == 0

    # Assigned fibres have an assignment and catalogid.
    n_assigned = configuration.fibre_data["assigned"].sum()
    assigned = a2f.where(A2F.assigned == True)
    assert assigned.count() == n_assigned
    assert all(row.assignment_pk is not None for row in assigned)


def test_write_to_database_replace_admin(
    configuration: Configuration,
    monkeypatch: pytest.MonkeyPatch,
):
    """Changing the user reconnects, which is not possible inside a transaction."""

    database = opsdb.database
    in_transaction: list[bool] = []

    monkeypatch.setitem(database._config, "admin", "test_admin")
    monkeypatch.setattr(
        database,
        "become_admin",
        lambda: in_transaction.append(database.in_transaction()),
    )

    configuration.write_to_database()
    configuration_id = configuration.configuration_id

    configuration.write_to_database(replace=True)

    assert configuration.configuration_id != configuration_id
    assert configuration.ingested

    # Called once for each external call to write_to_database().
    assert in_transaction == [False, False]


def test_write_to_database_not_ingested(configuration: Configuration):
    configuration.configuration_id = 999999

    assert configuration.ingested is False

    with pytest.raises(JaegerError, match="does not exists in opsdb"):
        configuration.write_to_database(replace=True)


def test_write_to_database_no_connection(
    configuration: Configuration,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(configuration_mod, "connect_database", lambda db: False)

    with pytest.raises(RuntimeError, match="Cannot connect to database"):
        configuration.write_to_database()


@pytest.mark.parametrize("design_id,expected", [(-999, None), (DESIGN_ID, DESIGN_ID)])
def test_write_to_database_manual(
    folded_fps: MockFPS,
    design_id: int,
    expected: int | None,
):
    check_database()

    manual = ManualConfiguration(
        _manual_positions(),
        "APO",
        fps=folded_fps,
        design_id=design_id,
    )
    manual.write_to_database()

    assert manual.configuration_id is not None
    db_conf = opsdb.Configuration.get_by_id(manual.configuration_id)
    assert db_conf.design_id == expected  # ty: ignore[missing-attribute]

    A2F = opsdb.AssignmentToFocal
    a2f = A2F.select().where(A2F.configuration_id == manual.configuration_id)  # ty: ignore[missing-attribute]
    assert a2f.count() == 1500
    assert all(row.assignment_pk is None for row in a2f)  # ty: ignore[missing-attribute]


# --- Summary files -----------------------------------------------------------------


def test_get_summary_file_path(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SDSSCORE_DIR", "/sdsscore")
    monkeypatch.setenv("SDSSCORE_LEGACY_DIR", "/legacy")

    path = Configuration._get_summary_file_path(12345, "APO", "F")
    assert path == "/sdsscore/apo/summary_files/012XXX/0123XX/confSummaryF-12345.par"

    path = Configuration._get_summary_file_path(12345, "LCO", "", legacy=True)
    assert path == "/legacy/lco/summary_files/0123XX/confSummary-12345.par"

    with pytest.raises(JaegerError, match="Configuration ID not set"):
        Configuration._get_summary_file_path(None, "APO", "")  # type: ignore

    monkeypatch.delenv("SDSSCORE_DIR")
    with pytest.raises(JaegerError, match="SDSSCORE_DIR"):
        Configuration._get_summary_file_path(1, "APO", "")


def test_get_summary_data_no_configuration_id(configuration: Configuration):
    with pytest.raises(JaegerError, match="loaded to the DB"):
        configuration.get_summary_data()


def test_get_summary_data(configuration: Configuration):
    configuration.configuration_id = 1234
    configuration.extra_summary_data = {"is_dithered": 1}

    # Mark one robot as offline.
    offline_pid = configuration.fibre_data[0, "positioner_id"]
    configuration.fibre_data = configuration.fibre_data.with_columns(
        offline=polars.col.positioner_id == offline_pid
    )

    header, fibermap = configuration.get_summary_data(headers={"temperature": 5.0})

    base_design = configuration.design
    assert base_design is not None

    assert header["configuration_id"] == 1234
    assert header["design_id"] == DESIGN_ID
    assert header["field_id"] == FIELD_ID
    assert header["raCen"] == pytest.approx(base_design.field.racen)
    assert header["decCen"] == pytest.approx(base_design.field.deccen)
    assert header["pa"] == pytest.approx(base_design.field.position_angle)
    assert header["robostrategy_run"] == base_design.field.rs_run
    assert header["observatory"] == "APO"
    assert header["epoch"] == pytest.approx(configuration.epoch)
    assert header["temperature"] == 5.0
    assert header["is_dithered"] == 1
    assert header["cloned_from"] == -999

    assert len(fibermap) == 1500

    # Sorted by positioner and fibre type.
    pids = numpy.array(fibermap["positionerId"])
    assert numpy.all(numpy.diff(pids) >= 0)

    spec_ids = {"APOGEE": 2, "BOSS": 1, "METROLOGY": -1}
    for fibre_type, spec_id in spec_ids.items():
        rows = fibermap[fibermap["fiberType"] == fibre_type]
        assert len(rows) == 500
        assert numpy.all(rows["spectrographId"] == spec_id)

    assigned = fibermap[fibermap["assigned"] == 1]
    unassigned = fibermap[fibermap["assigned"] == 0]
    assert len(assigned) == configuration.fibre_data["assigned"].sum()
    assert numpy.all(assigned["catalogid"] > 0)
    assert numpy.all(assigned["carton_to_target_pk"] > 0)
    assert numpy.all(assigned["firstcarton"] != "")
    assert numpy.all(unassigned["catalogid"] == -999)
    assert numpy.all(unassigned["firstcarton"] == "")

    offline = fibermap[fibermap["positionerId"] == offline_pid]
    assert numpy.all(offline["disabled"] == 1)
    assert numpy.sum(fibermap["disabled"]) == 3


def test_write_summary_exists(configuration: Configuration, sdsscore: pathlib.Path):
    configuration.configuration_id = 1234

    path = configuration.write_summary(write_parquet=False)
    assert path is not None and os.path.exists(path)
    assert configuration._summary_file == path

    with pytest.raises(JaegerError, match="exists"):
        configuration.write_summary(write_parquet=False)

    with pytest.warns(JaegerUserWarning, match="Overwriting"):
        configuration.write_summary(
            write_parquet=False,
            overwrite=True,
            headers={"temperature": 3.5},
        )

    assert float(yanny(path)["temperature"]) == 3.5


def test_write_summary_legacy(
    configuration: Configuration,
    sdsscore: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
):
    monkeypatch.setenv("SDSSCORE_LEGACY_DIR", str(tmp_path / "legacy"))

    configuration.configuration_id = 1234
    path = configuration.write_summary(write_parquet=False)
    assert path is not None

    legacy_path = tmp_path / "legacy/apo/summary_files/0012XX/confSummary-1234.par"
    assert legacy_path.exists()
    assert legacy_path.read_text() == pathlib.Path(path).read_text()


def test_write_summary_nothing(configuration: Configuration, sdsscore: pathlib.Path):
    configuration.configuration_id = 1234

    assert configuration.write_summary(write_yanny=False, write_parquet=False) is None
    assert not sdsscore.exists()


def test_write_summary_only_parquet(
    configuration: Configuration,
    sdsscore: pathlib.Path,
):
    configuration.configuration_id = 1234

    path = configuration.write_summary(write_yanny=False)

    assert path is not None and path.endswith("confSummary-1234.parquet")
    assert os.path.exists(path)
    assert not os.path.exists(path.replace(".parquet", ".par"))


def test_write_summary_parquet_fails(
    configuration: Configuration,
    sdsscore: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
):
    def raise_error(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(configuration_mod, "write_confSummary_parquet", raise_error)

    configuration.configuration_id = 1234

    with pytest.warns(JaegerUserWarning, match="Failed writing Parquet"):
        path = configuration.write_summary()

    # The Yanny file is still written.
    assert path is not None and os.path.exists(path)
    assert not os.path.exists(path.replace(".par", ".parquet"))


def test_write_summary_staging_and_link_fail(
    configuration: Configuration,
    sdsscore: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
):
    def raise_error(*args, **kwargs):
        raise OSError("cannot do it")

    monkeypatch.setattr(configuration_mod, "stage_confSummary_parquet", raise_error)
    monkeypatch.setattr(configuration_mod, "get_confSummaryS_path", raise_error)

    configuration.configuration_id = 1234

    with pytest.warns(JaegerUserWarning) as record:
        path = configuration.write_summary()

    messages = [str(rr.message) for rr in record]
    assert any("Failed staging Parquet" in msg for msg in messages)
    assert any("Failed updating the S flavour link" in msg for msg in messages)

    # Both files are still written.
    assert path is not None and os.path.exists(path)
    assert os.path.exists(path.replace(".par", ".parquet"))


def test_write_summary_assign_skies_no_mask(
    configuration: Configuration,
    sdsscore: pathlib.Path,
):
    command = MagicMock()
    command.status.is_done = False
    configuration.set_command(command)

    configuration.configuration_id = 1234
    path = configuration.write_summary(assign_skies=True)

    assert path is not None and os.path.exists(path)
    command.warning.assert_called_once()
    assert "The skies mask is not set" in command.warning.call_args.args[0]

    # No S link was created.
    assert not list(pathlib.Path(path).parent.glob("confSummaryS-*"))


# --- Cloning -----------------------------------------------------------------------


async def test_clone(configuration: Configuration, sdsscore: pathlib.Path):
    configuration.write_to_database()
    configuration_id = configuration.configuration_id
    assert configuration_id is not None

    configuration.write_summary()
    configuration.write_summary(flavour="F")

    new = await configuration.clone(design_id=21636, copy_summary_F=True)

    assert isinstance(new, Configuration)
    assert new.is_cloned is True
    assert new.cloned_from == configuration_id
    assert new.configuration_id is not None
    assert new.configuration_id != configuration_id
    assert new.design_id == 21636
    assert new.design is not None and new.design.design_id == 21636
    assert new.robot_grid is configuration.robot_grid
    assert new.ingested

    # The original is not modified.
    assert configuration.design_id == DESIGN_ID
    assert configuration.is_cloned is False

    db_conf = opsdb.Configuration.get_by_id(new.configuration_id)
    assert db_conf.design_id == 21636  # ty: ignore[missing-attribute]

    path = Configuration._get_summary_file_path(new.configuration_id, "APO", "")
    summary = yanny(path)
    assert int(summary["configuration_id"]) == new.configuration_id
    assert int(summary["design_id"]) == 21636
    assert int(summary["cloned_from"]) == configuration_id
    assert float(summary["temperature"]) == -999.0

    path_F = Configuration._get_summary_file_path(new.configuration_id, "APO", "F")
    summary_F = yanny(path_F)
    assert int(summary_F["configuration_id"]) == new.configuration_id
    assert int(summary_F["design_id"]) == 21636
    assert int(summary_F["cloned_from"]) == configuration_id
    assert os.path.exists(path_F.replace(".par", ".parquet"))

    # The FIBERMAP is the same as the original.
    original = yanny(Configuration._get_summary_file_path(configuration_id, "APO", ""))
    numpy.testing.assert_allclose(
        summary["FIBERMAP"]["alpha"],
        original["FIBERMAP"]["alpha"],
    )


async def test_clone_no_database(configuration: Configuration):
    with pytest.raises(AssertionError):
        await configuration.clone()

    configuration.configuration_id = 1234

    new = await configuration.clone(write_to_database=False)
    assert new.configuration_id is None
    assert new.cloned_from == 1234
    assert new.design_id == DESIGN_ID


# --- Offset trajectories -----------------------------------------------------------


@pytest.fixture(scope="module")
def swapped_base(base_design: Design):
    """The base design with swapped fibres and an FPS at the base design positions.

    Only includes the targets that can be reached with both fibres without collisions.

    """

    base = base_design.configuration

    fps = MockFPS("APO")
    fps.discard()

    design = copy.deepcopy(base_design)
    design.target_data = design.target_data.with_columns(
        fibre_type=polars.col.fibre_type.replace({"APOGEE": "BOSS", "BOSS": "APOGEE"})
    )
    swapped = Configuration(design, fps=fps, epoch=base.epoch)

    def get_targets(configuration: Configuration):
        rows = configuration.fibre_data.filter(polars.col.assigned & polars.col.valid)
        return {
            pid: (alpha, beta)
            for pid, alpha, beta in rows[["positioner_id", "alpha", "beta"]].iter_rows()
        }

    old, new = get_targets(base), get_targets(swapped)
    good = {
        pid
        for pid in old.keys() & new.keys()
        if numpy.abs(numpy.subtract(old[pid], new[pid])).max() < 30
    }

    # Fold the robots that collide in either of the configurations.
    grid = base._initialise_grid()
    while True:
        collided: set[int] = set()
        for positions in (old, new):
            for pid, robot in grid.robotDict.items():
                robot.setAlphaBeta(*(positions[pid] if pid in good else (10, 170)))
            collided |= set(grid.getCollidedRobotList())
        if not collided:
            break
        good -= collided

    for pid in good:
        fps[pid].alpha, fps[pid].beta = old[pid]

    swapped.fibre_data = swapped.fibre_data.with_columns(
        assigned=polars.col.assigned & polars.col.positioner_id.is_in(list(good))
    )

    yield swapped, fps, sorted(good)


@pytest.fixture()
def swapped(swapped_base):
    """A copy of the swapped configuration, its FPS, and the assigned robots."""

    base, base_fps, pids = swapped_base

    fps = MockFPS(
        "APO",
        {pid: {"alpha": pos.alpha, "beta": pos.beta} for pid, pos in base_fps.items()},
    )
    fps.discard()

    new = copy.deepcopy(base)
    new.fps = fps
    new.robot_grid = new._initialise_grid()

    yield new, fps, pids


def _get_targets(configuration: Configuration) -> dict[int, tuple[float, float]]:
    rows = configuration.fibre_data.filter(polars.col.assigned)
    return {
        pid: (alpha, beta)
        for pid, alpha, beta in rows[["positioner_id", "alpha", "beta"]].iter_rows()
    }


def _ends(trajectory, pid: int, index: int) -> tuple[float, float]:
    return tuple(trajectory[pid][arm][index][0] for arm in ("alpha", "beta"))


async def test_offset_paths(swapped, fast_kaiju):
    configuration, fps, pids = swapped
    assert len(pids) > 300

    targets = _get_targets(configuration)
    lattice = tuple(config["kaiju"]["lattice_position"])

    assert await configuration.get_offset_paths() is True

    offset = configuration.offset_trajectory
    assert offset is not None and len(offset) == 500

    for pid in fps:
        current = (fps[pid].alpha, fps[pid].beta)
        final = targets.get(pid, current)  # Unassigned robots do not move.

        assert _ends(offset, pid, 0) == pytest.approx(current)
        assert _ends(offset, pid, -1) == pytest.approx(final)

        # The robots can be folded from the new positions.
        assert _ends(configuration.to_destination, pid, 0) == pytest.approx(final)
        assert _ends(configuration.to_destination, pid, -1) == lattice
        assert _ends(configuration.from_destination, pid, 0) == lattice

    fdata = configuration.fibre_data
    assigned = fdata.filter(polars.col.assigned)
    assert assigned["on_target"].all()
    assert not assigned["reassigned"].any()
    assert not fdata["decollided"].any()

    unassigned = fdata.filter(~polars.col.positioner_id.is_in(pids))
    assert unassigned["reassigned"].all()
    assert not unassigned["on_target"].any()


async def test_offset_paths_kaiju(swapped):
    """Test the offset trajectory with the real kaiju path generation."""

    configuration, _, pids = swapped

    assert await configuration.get_offset_paths() is True
    assert configuration.offset_trajectory is not None
    assert configuration.to_destination is not None

    targets = _get_targets(configuration)
    for pid in pids:
        end = _ends(configuration.offset_trajectory, pid, -1)
        assert end == pytest.approx(targets[pid], abs=0.1)

    # The offset is much faster than folding.
    offset_time, fold_time = (
        max(arm[-1][1] for arms in trajectory.values() for arm in arms.values())
        for trajectory in (
            configuration.offset_trajectory,
            configuration.to_destination,
        )
    )
    assert offset_time < 10 < fold_time


async def test_offset_paths_speed(swapped, fast_kaiju):
    configuration, _, pids = swapped
    assert await configuration.get_offset_paths() is True

    speed = config["kaiju"]["speed"]
    end_time = configuration.offset_trajectory[pids[0]]["alpha"][-1][1]

    configuration.trajectory_speed = speed * 2
    configuration.update_trajectory_speed()

    delay = config["kaiju"]["path_delay"]
    new_time = configuration.offset_trajectory[pids[0]]["alpha"][-1][1]
    assert new_time - delay == pytest.approx((end_time - delay) * 2)


def _check_held(configuration: Configuration, fps: MockFPS, held: list[int]):
    """Checks that robots stay at their positions and are marked as off target."""

    for pid in held:
        current = (fps[pid].alpha, fps[pid].beta)
        assert _ends(configuration.offset_trajectory, pid, -1) == pytest.approx(current)

    rows = configuration.fibre_data.filter(polars.col.positioner_id.is_in(held))
    assert rows["decollided"].all() and rows["reassigned"].all()
    assert not rows["on_target"].any()
    assert rows["alpha"].to_list() == pytest.approx(
        [fps[pid].alpha for pid in rows["positioner_id"]]
    )


async def test_offset_paths_large_distance(swapped, fast_kaiju):
    """A robot that is far from its target is not moved."""

    configuration, fps, pids = swapped

    # Fold one robot. Folded robots do not collide with their neighbours.
    pid = next(pid for pid in pids if fps[pid].beta < 120)
    fps[pid].alpha, fps[pid].beta = config["kaiju"]["lattice_position"]

    assert await configuration.get_offset_paths() is True

    assert pid in configuration._decollided
    _check_held(configuration, fps, configuration._decollided)


async def test_offset_paths_large_angle(
    swapped,
    fast_kaiju,
    monkeypatch: pytest.MonkeyPatch,
):
    """A robot does not move if the arms would move by a large angle."""

    configuration, fps, _ = swapped
    targets = _get_targets(configuration)

    options = {"max_angle": 3.0}
    monkeypatch.setitem(config["configuration"], "offset_trajectory", options)

    # With the default fraction this is not an offset.
    await _check_no_offset(configuration)

    options = {"max_angle": 3.0, "max_large_move_fraction": 1.0}
    monkeypatch.setitem(config["configuration"], "offset_trajectory", options)
    assert await configuration.get_offset_paths() is True

    large = [
        pid
        for pid, target in targets.items()
        if numpy.abs(numpy.subtract(target, (fps[pid].alpha, fps[pid].beta))).max() > 3
    ]
    assert len(large) > 0
    assert set(large) <= set(configuration._decollided)
    _check_held(configuration, fps, configuration._decollided)


@pytest.mark.parametrize(
    "case",
    ["off_target", "on_target", "not_executed", "dither", "other_targets"],
)
async def test_offset_paths_already_off_target(
    swapped,
    fast_kaiju,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
):
    """Robots already off target do not count as requiring a large move."""

    configuration, fps, pids = swapped

    options = {"max_large_move_fraction": 0.0}
    monkeypatch.setitem(config["configuration"], "offset_trajectory", options)

    pid = next(pid for pid in pids if fps[pid].beta < 120)
    fps[pid].alpha, fps[pid].beta = config["kaiju"]["lattice_position"]

    is_pid = polars.col.positioner_id == pid
    off_target = is_pid if case != "on_target" else polars.lit(False)
    current = copy.deepcopy(configuration)
    current.fibre_data = current.fibre_data.with_columns(
        on_target=polars.col.assigned & ~off_target,
        catalogid=polars.col.catalogid + (1 if case == "other_targets" else 0),
    )
    current.executed = case != "not_executed"
    current.is_dither = case == "dither"
    fps.configuration = current

    if case == "off_target":
        assert await configuration.get_offset_paths() is True
        assert pid in configuration._decollided
        _check_held(configuration, fps, configuration._decollided)
    else:
        await _check_no_offset(configuration)


async def test_offset_paths_all_off_target(swapped, fast_kaiju):
    """Not an offset if none of the robots can reach their targets."""

    configuration, fps, pids = swapped

    # Leave only one target, and a robot that is far from it.
    pid = next(pid for pid in pids if fps[pid].beta < 120)
    fps[pid].alpha, fps[pid].beta = config["kaiju"]["lattice_position"]
    configuration.fibre_data = configuration.fibre_data.with_columns(
        assigned=polars.col.assigned & (polars.col.positioner_id == pid)
    )

    current = copy.deepcopy(configuration)
    current.fibre_data = current.fibre_data.with_columns(on_target=False)
    current.executed = True
    fps.configuration = current

    await _check_no_offset(configuration)


async def _check_no_offset(configuration: Configuration):
    """Checks that there is no offset and that the configuration is not modified."""

    fibre_data = configuration.fibre_data.clone()

    assert await configuration.get_offset_paths() is False

    assert configuration.fibre_data.equals(fibre_data)
    assert configuration.offset_trajectory is None
    assert configuration.to_destination is None
    assert configuration.from_destination is None
    assert configuration._decollided == []


async def test_offset_paths_folded(swapped, fast_kaiju):
    configuration, fps, _ = swapped
    fps.fold()

    await _check_no_offset(configuration)


async def test_offset_paths_other_design(swapped, fast_kaiju):
    """The robots are deployed but far from the targets."""

    configuration, fps, _ = swapped
    for positioner in fps.values():
        positioner.alpha, positioner.beta = 100.0, 170.0

    await _check_no_offset(configuration)


async def test_offset_paths_no_targets(swapped, fast_kaiju):
    configuration, *_ = swapped
    configuration.fibre_data = configuration.fibre_data.with_columns(assigned=False)

    await _check_no_offset(configuration)


async def test_offset_paths_unknown_position(swapped, fast_kaiju):
    configuration, fps, pids = swapped
    fps[pids[0]].alpha = None
    configuration.set_command(command := MagicMock())
    command.status.is_done = False

    await _check_no_offset(configuration)
    assert "is unknown" in command.warning.call_args.args[0]


@pytest.mark.parametrize("n_fail", [1, 2])
async def test_offset_paths_deadlock(
    swapped,
    monkeypatch: pytest.MonkeyPatch,
    n_fail: int,
):
    """Fails if there are deadlocks in the fold or offset trajectories."""

    configuration, *_ = swapped
    calls: list[int] = []

    async def _get_path_pair(robot_grid, **kwargs):
        calls.append(1)
        return *_paths_from_grid(robot_grid), len(calls) == n_fail, [1]

    monkeypatch.setattr(configuration_mod, "get_path_pair_in_executor", _get_path_pair)

    await _check_no_offset(configuration)
    assert len(calls) == n_fail


async def test_offset_paths_disabled(swapped, fast_kaiju):
    configuration, fps, pids = swapped
    fps[pids[0]].disabled = True

    assert await configuration.get_offset_paths() is True
    rows = configuration.fibre_data.filter(polars.col.positioner_id == pids[0])
    assert rows["offline"].all()
    assert not rows["on_target"].any()


def _place_pair(configuration: Configuration, fps: MockFPS, pids: list[int]):
    """Makes the target of a robot collide with a neighbour. Returns both robots."""

    grid = configuration.robot_grid
    for robot in grid.robotDict.values():
        robot.setAlphaBeta(fps[robot.id].alpha, fps[robot.id].beta)

    for pid in pids:
        robot = grid.robotDict[pid]
        alpha, beta = robot.alpha, robot.beta
        for dalpha, dbeta in [(a, b) for a in range(-28, 29, 4) for b in (-20, 0, 20)]:
            if not (0 <= alpha + dalpha <= 360 and 0 <= beta + dbeta <= 180):
                continue
            robot.setAlphaBeta(alpha + dalpha, beta + dbeta)
            if grid.isCollided(pid):
                return pid, (alpha + dalpha, beta + dbeta)
        robot.setAlphaBeta(alpha, beta)

    raise RuntimeError("Cannot find a collision.")


async def test_offset_paths_collision(
    swapped,
    fast_kaiju,
    monkeypatch: pytest.MonkeyPatch,
):
    """A robot that would collide at its target is not moved."""

    configuration, fps, pids = swapped
    monkeypatch.setitem(
        config["configuration"],
        "offset_trajectory",
        {"distance_tolerance": 20.0},
    )

    pid, (alpha, beta) = _place_pair(configuration, fps, pids)

    # Keep only the robot that collides so that the neighbours do not move.
    is_pid = polars.col.positioner_id == pid
    configuration.fibre_data = configuration.fibre_data.with_columns(
        assigned=polars.col.assigned & is_pid,
        alpha=polars.when(is_pid).then(alpha).otherwise(polars.col.alpha),
        beta=polars.when(is_pid).then(beta).otherwise(polars.col.beta),
    )

    assert await configuration.get_offset_paths() is True
    assert configuration._decollided == [pid]
    assert configuration.robot_grid.getCollidedRobotList() == []


async def test_offset_paths_current_collided(swapped, fast_kaiju):
    """Robots that do not move and are already collided cannot be fixed."""

    configuration, fps, pids = swapped

    pid, (alpha, beta) = _place_pair(configuration, fps, pids)
    fps[pid].alpha, fps[pid].beta = alpha, beta

    # Leave as assigned a robot that is not involved in the collision.
    collided = configuration.robot_grid.getCollidedRobotList()
    other = next(p for p in pids if p not in collided)
    configuration.fibre_data = configuration.fibre_data.with_columns(
        assigned=polars.col.assigned & (polars.col.positioner_id == other)
    )

    await _check_no_offset(configuration)


async def test_clone_drops_offset_trajectory(configuration: Configuration):
    configuration.configuration_id = 1
    configuration.offset_trajectory = {1: {"alpha": [(0, 0)], "beta": [(0, 0)]}}

    new = await configuration.clone(write_to_database=False)
    assert new.offset_trajectory is None


# --- DitheredConfiguration --------------------------------------------------------


def test_dithered_configuration(configuration: Configuration, folded_fps: MockFPS):
    configuration.configuration_id = 1234

    dithered = DitheredConfiguration(configuration, 2.0, fps=folded_fps)

    assert dithered.is_dither is True
    assert dithered.parent_configuration is configuration
    assert dithered.design_id == DESIGN_ID
    assert dithered.epoch == configuration.epoch
    assert dithered.radius == 2.0
    assert dithered.extra_summary_data == {
        "parent_configuration": 1234,
        "is_dithered": 1,
        "dither_radius": 2.0,
    }
    assert dithered.assignment.boresight is not None
    assert dithered.fibre_data.equals(configuration.fibre_data)
    assert dithered.fibre_data is not configuration.fibre_data

    other = DitheredConfiguration(configuration, 2.0, fps=folded_fps, epoch=2460000.0)
    assert other.epoch == 2460000.0


async def test_dithered_configuration_get_paths(
    configuration: Configuration,
    folded_fps: MockFPS,
    monkeypatch: pytest.MonkeyPatch,
):
    get_path_pair = AsyncMock(side_effect=fake_get_path_pair)
    monkeypatch.setattr(configuration_mod, "get_path_pair_in_executor", get_path_pair)

    alpha0, beta0 = config["kaiju"]["lattice_position"]

    dithered = DitheredConfiguration(configuration, 2.0, fps=folded_fps)
    to_destination = await dithered.get_paths()

    assert to_destination is dithered.to_destination
    assert dithered.trajectory_speed == config["kaiju"]["speed"]
    assert dithered.from_destination is not None
    assert get_path_pair.call_args.kwargs["ignore_initial_collisions"] is True

    # The dithered trajectory starts from the current (folded) positions.
    for pid in list(to_destination)[:5]:
        assert to_destination[pid]["alpha"][0][0] == alpha0
        assert to_destination[pid]["beta"][0][0] == beta0

    fdata = dithered.fibre_data
    assert fdata["valid"].all()
    assert not fdata["on_target"].any()
    assert fdata["xwok_kaiju"].is_null().all()
    assert fdata["xwok_measured"].is_null().all()

    # The new alpha/beta positions are the final points of the trajectory.
    pid = next(iter(to_destination))
    row = fdata.filter(polars.col.positioner_id == pid).row(0, named=True)
    assert row["alpha"] == pytest.approx(to_destination[pid]["alpha"][-1][0])
    assert row["beta"] == pytest.approx(to_destination[pid]["beta"][-1][0])


async def test_dithered_configuration_get_paths_fails(
    configuration: Configuration,
    folded_fps: MockFPS,
    monkeypatch: pytest.MonkeyPatch,
):
    get_path_pair = AsyncMock(return_value=(None, None, True, []))
    monkeypatch.setattr(configuration_mod, "get_path_pair_in_executor", get_path_pair)

    dithered = DitheredConfiguration(configuration, 2.0, fps=folded_fps)

    with pytest.raises(ValueError, match="Failed generating"):
        await dithered.get_paths()


# --- ManualConfiguration --------------------------------------------------------


def test_manual_configuration_from_positions(folded_fps: MockFPS):
    positions = _manual_positions(20.0, 160.0)

    manual = ManualConfiguration.create_from_positions("APO", positions, fps=folded_fps)

    assert manual.design is None
    assert manual.design_id == -999
    assert manual.fibre_data.height == 1500
    numpy.testing.assert_allclose(manual.fibre_data["alpha"], 20.0)
    numpy.testing.assert_allclose(manual.fibre_data["beta"], 160.0)

    positions.pop(next(iter(positions)))
    with pytest.raises(ValueError, match="not provided"):
        ManualConfiguration.create_from_positions("APO", positions, fps=folded_fps)


def test_manual_configuration_summary(folded_fps: MockFPS, sdsscore: pathlib.Path):
    manual = ManualConfiguration(_manual_positions(), "APO", fps=folded_fps)
    manual.configuration_id = 1234

    path = manual.write_summary()
    assert path is not None

    summary = yanny(path)
    assert int(summary["design_id"]) == -999
    assert int(summary["field_id"]) == -999
    assert summary["robostrategy_run"] == "NA"
    assert numpy.all(summary["FIBERMAP"]["catalogid"] == -999)
    assert numpy.all(summary["FIBERMAP"]["firstcarton"] == "")


def test_manual_configuration_field_centre(folded_fps: MockFPS):
    field_centre = (194.06, 37.92)

    manual = ManualConfiguration(
        _manual_positions(),
        "APO",
        fps=folded_fps,
        field_centre=field_centre,
    )

    # Recompute at a time at which the field transits at APO, so that the
    # observed boresight is well above the horizon.
    manual.recompute_coordinates(epoch=2461114.8528)

    boresight = manual.assignment.boresight
    assert boresight is not None
    assert boresight[0, 0] > 80  # Altitude
    numpy.testing.assert_allclose(ICRS(boresight)[0], field_centre, atol=1e-4)

    ra = manual.fibre_data["ra_epoch"].to_numpy()
    dec = manual.fibre_data["dec_epoch"].to_numpy()
    assert numpy.isfinite(ra).all() and numpy.isfinite(dec).all()

    # All the fibres are within the FPS field of view.
    ra0, dec0 = numpy.radians(field_centre)
    cos_sep = numpy.sin(dec0) * numpy.sin(numpy.radians(dec)) + numpy.cos(
        dec0
    ) * numpy.cos(numpy.radians(dec)) * numpy.cos(numpy.radians(ra) - ra0)
    assert numpy.degrees(numpy.arccos(numpy.clip(cos_sep, -1, 1))).max() < 1.6


# --- Design ----------------------------------------------------------------------


def test_design_does_not_exist():
    check_database()

    with pytest.raises(ValueError, match="does not exist"):
        Design(1, fps=MagicMock())


def test_design_no_wok_calibration(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(design_mod.calibration, "wokCoords", None)

    with pytest.raises(RuntimeError, match="WOKCALIB_DIR"):
        Design(DESIGN_ID)


def test_design_no_database(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(design_mod, "connect_database", lambda db: False)

    with pytest.raises(RuntimeError, match="Cannot connect to database"):
        Design(DESIGN_ID, fps=MagicMock())

    with pytest.raises(RuntimeError, match="Database is not connected"):
        Design.check_design(DESIGN_ID, "APO")


def test_design_get_target_data_no_database(
    base_design: Design,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(design_mod, "connect_database", lambda db: False)

    with pytest.raises(RuntimeError, match="Database is not connected"):
        base_design.get_target_data()


@pytest.mark.parametrize(
    "dbname,bp,rp",
    [("sdss5db", "bp", "rp"), ("sdss6db", "gaia_bp", "gaia_rp")],
)
def test_design_get_target_data_query(
    monkeypatch: pytest.MonkeyPatch,
    dbname: str,
    bp: str,
    rp: str,
):
    """The query uses the models and column names of the configured database."""

    class QueryExecuted(Exception):
        pass

    def execute(query, *args, **kwargs):
        raise QueryExecuted(query.sql()[0])

    monkeypatch.setitem(config["database"], "dbname", dbname)
    monkeypatch.setattr(design_mod, "connect_database", lambda db: True)
    monkeypatch.setattr(get_database_module("targetdb").database, "execute", execute)

    design = Design.__new__(Design)
    design.design_id = DESIGN_ID

    with pytest.raises(QueryExecuted) as err:
        design.get_target_data()

    query = str(err.value)
    assert f'."{bp}" AS "bp"' in query
    assert f'."{rp}" AS "rp"' in query


@pytest.mark.parametrize(
    "design_id,site,expected",
    [
        (DESIGN_ID, "APO", True),
        (DESIGN_ID, "LCO", False),
        (502706, "LCO", True),
        (502706, "APO", False),
        (999999, "APO", False),
    ],
)
def test_design_check_design(design_id: int, site: str, expected: bool):
    check_database()

    assert Design.check_design(design_id, site) is expected


def test_design_repr_and_target_data_dict(base_design: Design):
    assert repr(base_design) == f"<Design (design_id={DESIGN_ID})>"

    target_data = base_design.get_target_data_dict()
    assert len(target_data) == base_design.target_data.height

    hole_id = base_design.target_data[0, "hole_id"]
    assert target_data[hole_id]["catalogid"] == base_design.target_data[0, "catalogid"]


def test_design_no_configuration(folded_fps: MockFPS):
    check_database()

    design = Design(DESIGN_ID, fps=folded_fps, create_configuration=False)

    assert not hasattr(design, "configuration")
    assert design.field.field_id == FIELD_ID
    assert design.field.observatory == "APO"


async def test_design_create_async(folded_fps: MockFPS):
    check_database()

    epoch = 2460427.0

    design = await Design.create_async(
        DESIGN_ID,
        fps=folded_fps,
        epoch=epoch,
        scale=1.0001,
        boss_wavelength=5400.0,
        apogee_wavelength=16000.0,
    )

    assert isinstance(design.configuration, Configuration)
    assert design.configuration.design is design
    assert design.configuration.epoch == pytest.approx(epoch)
    assert design.configuration.scale == 1.0001
    assert design.configuration.assignment.scale == 1.0001

    boss = design.configuration.fibre_data.filter(polars.col.fibre_type == "BOSS")
    apogee = design.configuration.fibre_data.filter(polars.col.fibre_type == "APOGEE")
    assert (boss["wavelength"] == 5400.0).all()
    assert (apogee["wavelength"] == 16000.0).all()
