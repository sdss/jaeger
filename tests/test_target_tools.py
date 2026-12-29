#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_target_tools.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

"""Tests for `jaeger.target.tools`."""

from __future__ import annotations

import json
import os
import pathlib
import shutil

import numpy
import polars
import pytest

from sdsstools import yanny

import jaeger
import jaeger.target.tools as tools_mod
from jaeger import config
from jaeger.exceptions import JaegerError
from jaeger.fps import _FPS_INSTANCES, FPS
from jaeger.target.configuration import Configuration, ManualConfiguration
from jaeger.target.tools import (
    configuration_to_dataframe,
    confSummary_to_dict,
    copy_summary_file,
    create_random_configuration,
    get_confSummaryS_path,
    get_fibermap_table,
    get_tonight_targets,
    get_wok_data,
    read_confSummary,
)
from jaeger.testing import MockFPS

from . import check_database


TEST_CONFSUMMARY = pathlib.Path(__file__).parent / "data/confSummary-test.par"


# --- Fake kaiju functions --------------------------------------------------------


def _paths_from_grid(robot_grid):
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


def make_path_pair(n_deadlocks: list[int]):
    """Returns a fake path pair function.

    The n-th call returns ``n_deadlocks[n]`` deadlocks. Calls beyond the length of
    the list succeed.

    """

    calls: list[int] = []

    async def _get_path_pair(robot_grid, **kwargs):
        calls.append(1)
        if len(calls) > 50:
            raise RuntimeError("Too many calls.")

        to_destination, from_destination = _paths_from_grid(robot_grid)

        n_calls = len(calls)
        n_dead = n_deadlocks[n_calls - 1] if n_calls <= len(n_deadlocks) else 0
        if n_dead == 0:
            return to_destination, from_destination, False, []

        online = [r.id for r in robot_grid.robotDict.values() if not r.isOffline]
        return to_destination, from_destination, True, online[:n_dead]

    _get_path_pair.calls = calls  # type: ignore

    return _get_path_pair


async def no_decollide(robot_grid, **kwargs):
    return robot_grid, []


# --- Fixtures ----------------------------------------------------------------------


@pytest.fixture()
def folded_fps(monkeypatch: pytest.MonkeyPatch):
    """A folded mock FPS that is returned by ``FPS.get_instance()``."""

    fps = MockFPS("APO")
    monkeypatch.setitem(_FPS_INSTANCES, FPS, fps)

    yield fps

    fps.discard()


@pytest.fixture()
def fast_kaiju(monkeypatch: pytest.MonkeyPatch):
    """Replaces the kaiju functions with fast fakes. Returns the path pair mock."""

    monkeypatch.setattr(tools_mod, "decollide_in_executor", no_decollide)

    path_pair = make_path_pair([])
    monkeypatch.setattr(tools_mod, "get_path_pair_in_executor", path_pair)

    yield path_pair


@pytest.fixture()
def sdsscore(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path):
    sdsscore_dir = tmp_path / "sdsscore"

    monkeypatch.setenv("SDSSCORE_DIR", str(sdsscore_dir))
    monkeypatch.delenv("SDSSCORE_LEGACY_DIR", raising=False)
    monkeypatch.setitem(jaeger.config, "observatory", "APO")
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


def _copy_test_summary(configuration_id: int, flavour: str = "") -> pathlib.Path:
    path = pathlib.Path(
        Configuration._get_summary_file_path(configuration_id, "APO", flavour)
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(TEST_CONFSUMMARY, path)

    return path


# --- get_wok_data ------------------------------------------------------------------


def test_get_wok_data():
    observatory = "APO"
    wok_data = get_wok_data(observatory)

    assert wok_data.height == 500
    assert (wok_data["site"] == observatory).all()
    assert wok_data["holeID"].is_sorted()
    assert not any(col.endswith("_right") for col in wok_data.columns)

    for column in ["positionerID", "xWok", "apX", "bossX", "metX", "alphaArmLen"]:
        assert column in wok_data.columns


# --- create_random_configuration ---------------------------------------------------


async def test_random_configuration_safe(folded_fps: MockFPS, fast_kaiju):
    configuration = await create_random_configuration(folded_fps, seed=5)

    assert isinstance(configuration, ManualConfiguration)
    assert configuration.to_destination is not None
    assert configuration.from_destination is not None
    assert len(configuration.from_destination) == 500
    assert len(fast_kaiju.calls) == 1
    assert configuration.trajectory_speed == config["kaiju"]["speed"]

    # In safe mode the betas are in the safe range.
    betas = configuration.fibre_data["beta"].to_numpy()
    assert numpy.all((betas >= 165) & (betas <= 175))

    # The trajectory ends at the lattice position.
    alpha0, beta0 = config["kaiju"]["lattice_position"]
    for path in configuration.to_destination.values():
        assert path["alpha"][-1][0] == alpha0
        assert path["beta"][-1][0] == beta0

    # The same seed gives the same configuration.
    other = await create_random_configuration(folded_fps, seed=5)
    assert other.fibre_data["alpha"].equals(configuration.fibre_data["alpha"])


async def test_random_configuration_safe_mode_config(
    folded_fps: MockFPS,
    fast_kaiju,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setitem(config, "safe_mode", {"min_beta": 172, "max_beta": 175})

    configuration = await create_random_configuration(folded_fps, seed=1)

    betas = configuration.fibre_data["beta"].to_numpy()
    assert numpy.all((betas >= 172) & (betas <= 175))


async def test_random_configuration_uniform(folded_fps: MockFPS, fast_kaiju):
    configuration = await create_random_configuration(
        folded_fps,
        seed=2,
        uniform=(10, 20, 100, 110),
    )

    alphas = configuration.fibre_data["alpha"].to_numpy()
    betas = configuration.fibre_data["beta"].to_numpy()
    assert numpy.all((alphas >= 10) & (alphas <= 20))
    assert numpy.all((betas >= 100) & (betas <= 110))


async def test_random_configuration_sea_anemone(folded_fps: MockFPS, fast_kaiju):
    configuration = await create_random_configuration(
        folded_fps,
        seed=3,
        sea_anemone=True,
    )

    numpy.testing.assert_allclose(configuration.fibre_data["beta"], 9.0)

    alphas = configuration.fibre_data["alpha"].to_numpy()
    assert numpy.all((alphas >= 2) & (alphas <= 358))


async def test_random_configuration_unsafe(folded_fps: MockFPS, fast_kaiju):
    configuration = await create_random_configuration(
        folded_fps,
        seed=4,
        safe=False,
    )

    # Some betas are outside the safe range.
    betas = configuration.fibre_data["beta"].to_numpy()
    assert numpy.any(betas < 165)


async def test_random_configuration_disabled(fast_kaiju, monkeypatch):
    alpha0, beta0 = config["kaiju"]["lattice_position"]

    pid = int(get_wok_data("APO")[0, "positionerID"])
    fps = MockFPS("APO", positioner_data={pid: {"disabled": True}})
    monkeypatch.setitem(_FPS_INSTANCES, FPS, fps)

    configuration = await create_random_configuration(fps, seed=6)

    # The disabled robot is not moved.
    rows = configuration.fibre_data.filter(polars.col.positioner_id == pid)
    numpy.testing.assert_allclose(rows["alpha"], alpha0)
    numpy.testing.assert_allclose(rows["beta"], beta0)


async def test_random_configuration_decollision_fails(
    folded_fps: MockFPS,
    fast_kaiju,
    monkeypatch: pytest.MonkeyPatch,
):
    async def fail_decollide(robot_grid, **kwargs):
        raise JaegerError("cannot decollide")

    monkeypatch.setattr(tools_mod, "decollide_in_executor", fail_decollide)

    with pytest.raises(JaegerError, match="Decollision failed"):
        await create_random_configuration(folded_fps, seed=1)


async def test_random_configuration_unlock_deadlocks(
    folded_fps: MockFPS,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(tools_mod, "decollide_in_executor", no_decollide)

    # One deadlock the first time, then succeeds.
    path_pair = make_path_pair([1])
    monkeypatch.setattr(tools_mod, "get_path_pair_in_executor", path_pair)

    configuration = await create_random_configuration(folded_fps, seed=1)

    assert isinstance(configuration, ManualConfiguration)
    assert len(path_pair.calls) == 2  # type: ignore


async def test_random_configuration_unlock_deadlocks_new_seed(
    folded_fps: MockFPS,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(tools_mod, "decollide_in_executor", no_decollide)

    # The deadlocks cannot be fixed in deadlock_retries=2 so a new seed is tried.
    path_pair = make_path_pair([1, 1, 1])
    monkeypatch.setattr(tools_mod, "get_path_pair_in_executor", path_pair)

    configuration = await create_random_configuration(
        folded_fps,
        seed=1,
        deadlock_retries=2,
    )

    assert isinstance(configuration, ManualConfiguration)
    assert len(path_pair.calls) == 4  # type: ignore


async def test_random_configuration_unlock_decollision_fails(
    folded_fps: MockFPS,
    monkeypatch: pytest.MonkeyPatch,
):
    n_calls: list[int] = []

    async def decollide(robot_grid, **kwargs):
        n_calls.append(1)
        if len(n_calls) > 1:
            raise JaegerError("cannot decollide")
        return robot_grid, []

    monkeypatch.setattr(tools_mod, "decollide_in_executor", decollide)
    monkeypatch.setattr(tools_mod, "get_path_pair_in_executor", make_path_pair([1]))

    with pytest.raises(JaegerError, match="cannot remove deadlocks"):
        await create_random_configuration(folded_fps, seed=1)


async def test_random_configuration_too_many_deadlocks(
    folded_fps: MockFPS,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(tools_mod, "decollide_in_executor", no_decollide)

    # Too many deadlocks the first time, then a new seed succeeds.
    path_pair = make_path_pair([10])
    monkeypatch.setattr(tools_mod, "get_path_pair_in_executor", path_pair)

    configuration = await create_random_configuration(folded_fps, seed=1)
    assert isinstance(configuration, ManualConfiguration)
    assert len(path_pair.calls) == 2  # type: ignore

    # Always too many deadlocks.
    path_pair = make_path_pair([10] * 50)
    monkeypatch.setattr(tools_mod, "get_path_pair_in_executor", path_pair)

    with pytest.raises(JaegerError, match="Reached the limit of retries"):
        await create_random_configuration(folded_fps, seed=1)

    assert len(path_pair.calls) == 6  # type: ignore


async def test_random_configuration_retry_keeps_options(
    folded_fps: MockFPS,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(tools_mod, "decollide_in_executor", no_decollide)
    monkeypatch.setattr(tools_mod, "get_path_pair_in_executor", make_path_pair([10]))

    configuration = await create_random_configuration(
        folded_fps,
        seed=1,
        sea_anemone=True,
    )

    numpy.testing.assert_allclose(configuration.fibre_data["beta"], 9.0)


async def test_random_configuration_retry_unlock_keeps_options(
    folded_fps: MockFPS,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(tools_mod, "decollide_in_executor", no_decollide)
    # Deadlocks that cannot be unlocked (1 initial + 1 retry), then success.
    monkeypatch.setattr(tools_mod, "get_path_pair_in_executor", make_path_pair([2, 2]))

    configuration = await create_random_configuration(
        folded_fps,
        seed=1,
        sea_anemone=True,
        deadlock_retries=1,
    )

    numpy.testing.assert_allclose(configuration.fibre_data["beta"], 9.0)


def test_read_confSummary_observatory(sdsscore: pathlib.Path):
    with pytest.raises(FileNotFoundError, match="/lco/summary_files/000XXX/"):
        read_confSummary(26, observatory="LCO")


# --- copy_summary_file -------------------------------------------------------------


def test_copy_summary_file_missing(sdsscore: pathlib.Path):
    assert copy_summary_file(1, 2, 100) is None
    assert not sdsscore.exists()


def test_copy_summary_file(sdsscore: pathlib.Path):
    _copy_test_summary(26)

    copy_summary_file(26, 27, 100, write_parquet=False)

    new_path = Configuration._get_summary_file_path(27, "APO", "")
    new = yanny(new_path)

    assert int(new["configuration_id"]) == 27
    assert int(new["design_id"]) == 100
    assert int(new["cloned_from"]) == 26

    # The FIBERMAP is not modified.
    original = yanny(str(TEST_CONFSUMMARY))
    for column in ["positionerId", "fiberType", "catalogid", "alpha", "beta"]:
        numpy.testing.assert_array_equal(
            new["FIBERMAP"][column],
            original["FIBERMAP"][column],
        )

    assert not pathlib.Path(new_path).with_suffix(".parquet").exists()


def test_copy_summary_file_no_design_id(sdsscore: pathlib.Path):
    _copy_test_summary(26, "F")

    copy_summary_file(26, 27, flavour="F", write_parquet=True)

    new_path = pathlib.Path(Configuration._get_summary_file_path(27, "APO", "F"))
    new = yanny(str(new_path))

    # Only the configuration_id is changed.
    assert int(new["configuration_id"]) == 27
    assert int(new["design_id"]) == 21636
    assert int(new["cloned_from"]) == -999

    df = polars.read_parquet(new_path.with_suffix(".parquet"))
    assert df["configuration_id"].unique().to_list() == [27]
    assert df["flavour"].unique().to_list() == ["F"]


def test_copy_summary_file_failures(
    sdsscore: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
):
    orig_path = _copy_test_summary(26)
    os.symlink(orig_path.name, get_confSummaryS_path(orig_path))

    def raise_error(*args, **kwargs):
        raise OSError("failed")

    monkeypatch.setattr(tools_mod, "link_confSummaryS", raise_error)
    monkeypatch.setattr(tools_mod, "stage_confSummary_parquet", raise_error)

    warnings: list[str] = []
    monkeypatch.setattr(tools_mod.log, "warning", lambda msg: warnings.append(msg))

    copy_summary_file(26, 27, 100, write_parquet=True)

    new_path = pathlib.Path(Configuration._get_summary_file_path(27, "APO", ""))
    assert new_path.exists()
    assert new_path.with_suffix(".parquet").exists()

    warnings = [msg for msg in warnings if msg.startswith("Failed")]
    assert len(warnings) == 3
    assert "Failed creating the S flavour link" in warnings[0]
    assert "Failed creating the S flavour link" in warnings[1]
    assert "Failed staging Parquet summary file" in warnings[2]


def test_copy_summary_file_parquet_fails(
    sdsscore: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _copy_test_summary(26)

    def raise_error(*args, **kwargs):
        raise OSError("failed")

    monkeypatch.setattr(tools_mod, "write_confSummary_parquet", raise_error)

    warnings: list[str] = []
    monkeypatch.setattr(tools_mod.log, "warning", lambda msg: warnings.append(msg))

    copy_summary_file(26, 27, 100, write_parquet=True)

    new_path = pathlib.Path(Configuration._get_summary_file_path(27, "APO", ""))
    assert new_path.exists()
    assert not new_path.with_suffix(".parquet").exists()
    assert "Failed writing Parquet summary file: failed" in warnings


# --- read_confSummary --------------------------------------------------------------


def test_read_confSummary():
    header, df = read_confSummary(TEST_CONFSUMMARY)

    assert header["configuration_id"] == 26
    assert isinstance(header["configuration_id"], int)
    assert header["focal_scale"] == 1.0
    assert isinstance(header["raCen"], float)
    assert header["robostrategy_run"] == "epsilon-7-core-0"
    assert "FIBERMAP" not in header

    assert df.height == 1500
    assert df["positionerId"].is_sorted()
    assert df["fiberType"].dtype == polars.String
    assert set(df["fiberType"].unique()) == {"APOGEE", "BOSS", "METROLOGY"}


def test_read_confSummary_not_found(tmp_path: pathlib.Path):
    with pytest.raises(FileNotFoundError):
        read_confSummary(tmp_path / "confSummary-1.par")


def test_read_confSummary_configuration_id(sdsscore: pathlib.Path):
    _copy_test_summary(26)

    header, _ = read_confSummary(26)
    assert header["configuration_id"] == 26


# --- configuration_to_dataframe ----------------------------------------------------


def test_configuration_to_dataframe_write_path(
    folded_fps: MockFPS,
    tmp_path: pathlib.Path,
):
    positions: dict[int, tuple[float | None, float | None]] = {
        pid: (10.0, 170.0) for pid in get_wok_data("APO")["positionerID"]
    }
    configuration = ManualConfiguration(positions, "APO")

    with pytest.raises(JaegerError, match="loaded to the DB"):
        configuration_to_dataframe(configuration)

    configuration.configuration_id = 1234

    path = tmp_path / "test.parquet"
    df = configuration_to_dataframe(
        configuration,
        flavour="F",
        write=True,
        write_path=path,
    )

    assert path.exists()
    assert polars.read_parquet(path).equals(df)
    assert df["flavour"].unique().to_list() == ["F"]
    assert df["configuration_id"].unique().to_list() == [1234]
    numpy.testing.assert_allclose(df["alpha"], 10.0)


# --- get_tonight_targets -----------------------------------------------------------


def test_get_tonight_targets():
    check_database()

    df = get_tonight_targets()

    assert isinstance(df, polars.DataFrame)
    assert df.columns == ["catalogid"]


def test_confSummary_to_dict():
    fibermap, default = get_fibermap_table(2)
    for ii in range(2):
        fibermap[ii] = tuple(default.values())

    fibermap["alpha"][0] = 10.1
    fibermap["xwok"][0] = numpy.nan
    fibermap["mag"][0] = [1.1, numpy.inf, 2, 3, 4]

    header = {"design_id": None, "MJD": numpy.int64(61000), "pa": numpy.nan}
    data = confSummary_to_dict(header, fibermap)

    assert data["header"] == {"design_id": -999, "MJD": 61000, "pa": -999.0}
    assert list(data["fibermap"]) == list(default)
    assert data["fibermap"]["alpha"] == [10.1, -999.0]
    assert data["fibermap"]["xwok"] == [-999.0, -999.0]
    assert data["fibermap"]["mag"][0] == [1.1, -999.0, 2.0, 3.0, 4.0]
    assert data["fibermap"]["holeId"] == ["", ""]

    # Must be valid JSON.
    json.dumps(data, allow_nan=False)
