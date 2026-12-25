#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2024-04-27
# @Filename: test_design.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import pathlib

import numpy
import polars
import pytest

from coordio.utils import object_offset
from sdssdb.peewee.sdss5db import opsdb
from sdsstools import yanny

import jaeger
from jaeger.target.configuration import Configuration
from jaeger.target.design import Design, get_magloss_interpolator
from jaeger.target.schemas import CONFSUMMARY_PARQUET_SCHEMA
from jaeger.target.tools import configuration_to_dataframe
from jaeger.testing import MockFPS

from . import check_database, check_fps_calibrations_version


@pytest.fixture(autouse=True)
def disable_too_replacement(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setitem(
        jaeger.config["configuration"]["targets_of_opportunity"],
        "replace",
        False,
    )


async def test_create_design():
    check_database()

    design = Design(21637)

    assert design.configuration.fibre_data.height == 1500

    assigned = design.configuration.fibre_data.filter(polars.col.assigned)
    assert assigned.height == 499


async def test_configuration_write(tmp_path: pathlib.Path):
    check_database()

    design = Design(21637)

    assert opsdb.Configuration.select().count() == 0
    assert opsdb.AssignmentToFocal.select().count() == 0

    design.configuration.write_to_database()

    assert (
        opsdb.Configuration.select()
        .where(opsdb.Configuration.design_id == 21637)  # ty: ignore[missing-attribute]
        .exists()
    )

    assert opsdb.AssignmentToFocal.select().count() == 1500

    confSummary_path = tmp_path / "confSummary.par"
    design.configuration.write_summary(confSummary_path)

    assert confSummary_path.exists()


async def test_configuration_compare_confSummary(tmp_path: pathlib.Path):
    check_database()
    check_fps_calibrations_version()

    design = Design(21636, epoch=2460427)

    design.configuration.write_to_database()
    confSummary_path = tmp_path / "confSummary.par"
    design.configuration.write_summary(confSummary_path)

    yanny_new = yanny(str(confSummary_path))
    yanny_test = yanny(str(pathlib.Path(__file__).parent / "data/confSummary-test.par"))

    assert yanny_new["epoch"] == yanny_test["epoch"]

    fmap_new = yanny_new["FIBERMAP"]
    fmap_test = yanny_test["FIBERMAP"]

    numpy.testing.assert_allclose(fmap_new["alpha"], fmap_test["alpha"], atol=1e-4)
    numpy.testing.assert_allclose(fmap_new["beta"], fmap_test["beta"], atol=1e-4)

    numpy.testing.assert_allclose(fmap_new["ra"], fmap_test["ra"], atol=1e-4)
    numpy.testing.assert_allclose(fmap_new["dec"], fmap_test["dec"], atol=1e-4)

    numpy.testing.assert_allclose(fmap_new["racat"], fmap_test["racat"], atol=1e-4)
    numpy.testing.assert_allclose(fmap_new["deccat"], fmap_test["deccat"], atol=1e-4)

    numpy.testing.assert_allclose(fmap_new["xFocal"], fmap_test["xFocal"], atol=1e-4)
    numpy.testing.assert_allclose(fmap_new["yFocal"], fmap_test["yFocal"], atol=1e-4)


async def test_configuration_to_dataframe(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
):
    check_database()

    design = Design(21637)
    design.configuration.write_to_database()

    configuration_id = design.configuration.configuration_id

    monkeypatch.setenv("SDSSCORE_DIR", str(tmp_path))

    df = configuration_to_dataframe(
        design.configuration,
        headers={"temperature": 10.0, "bad_col": 0.0},
        write=True,
    )

    assert isinstance(df, polars.DataFrame)
    assert df.height == 1500
    assert df.schema == polars.Schema(CONFSUMMARY_PARQUET_SCHEMA)
    assert df[0, "temperature"] == 10
    assert df[0, "configuration_id"] == configuration_id
    assert df[0, "design_id"] == 21637
    assert df["flavour"].unique().to_list() == [""]
    assert "bad_col" not in df.columns

    # The configuration_id depends on how many configurations other tests have
    # written, since the database sequence is not reset.
    assert configuration_id is not None
    file_path = (
        tmp_path
        / "apo"
        / "summary_files"
        / f"{int(configuration_id / 1000):03d}XXX"
        / f"{int(configuration_id / 100):04d}XX"
        / f"confSummary-{configuration_id}.parquet"
    )
    assert file_path.exists()


async def test_write_summary_parquet(tmp_path: pathlib.Path):
    check_database()

    design = Design(21636, epoch=2460427)
    design.configuration.write_to_database()

    # Set a zero proper motion and parallax to check that they are not
    # treated as missing values.
    assigned_hole_ids = design.configuration.fibre_data.filter(polars.col.assigned)[
        "hole_id"
    ]
    zero_hole_id = assigned_hole_ids[0]

    design.target_data = design.target_data.with_columns(
        [
            polars.when(polars.col.hole_id == zero_hole_id)
            .then(0.0)
            .otherwise(polars.col(column))
            .cast(polars.Float32)
            .alias(column)
            for column in ["pmra", "pmdec", "parallax"]
        ]
    )

    confSummary_path = tmp_path / "confSummary.par"
    design.configuration.write_summary(confSummary_path)

    # With a custom path the Parquet file is written next to the Yanny file.
    parquet_path = tmp_path / "confSummary.parquet"
    assert confSummary_path.exists()
    assert parquet_path.exists()

    df = polars.read_parquet(parquet_path)
    assert df.schema == polars.Schema(CONFSUMMARY_PARQUET_SCHEMA)

    # Compare with the Yanny file.
    yanny_data = yanny(str(confSummary_path))
    fibermap = yanny_data["FIBERMAP"]
    fibermap.sort(order=["positionerId", "fiberType"])

    numpy.testing.assert_array_equal(df["positionerId"], fibermap["positionerId"])
    for column in ["alpha", "beta", "xFocal", "yFocal", "ra", "dec"]:
        numpy.testing.assert_allclose(
            df[column].fill_null(-999.0),
            fibermap[column],
        )

    assigned = fibermap["assigned"] == 1
    numpy.testing.assert_array_equal(
        df.filter(polars.col.assigned == 1)["catalogid"],
        fibermap["catalogid"][assigned],
    )

    # Missing values are nulls.
    assert df.filter(polars.col.assigned == 0)["catalogid"].is_null().all()
    assert df["cloned_from"].is_null().all()
    assert df["rotator_angle"].is_null().all()

    assert df[0, "epoch"] == float(yanny_data["epoch"])
    assert df[0, "design_id"] == 21636

    # Zero proper motion and parallax are kept in both files.
    zero_mask = (fibermap["holeId"] == zero_hole_id) & (fibermap["assigned"] == 1)
    zero_fibermap = fibermap[zero_mask]
    zero_df = df.filter(polars.col.holeId == zero_hole_id, polars.col.assigned == 1)
    assert len(zero_fibermap) == 1 and zero_df.height == 1
    for column in ["pmra", "pmdec", "parallax"]:
        assert (zero_fibermap[column] == 0.0).all()
        assert (zero_df[column] == 0.0).all()


@pytest.mark.parametrize(
    "write_yanny,write_parquet,attribute,use_s3_bucket",
    [
        (True, True, None, False),
        (True, True, None, True),
        (True, False, None, True),
        (False, True, None, True),
        (True, True, False, True),
        (True, False, True, False),
    ],
)
async def test_write_summary_options(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    write_yanny: bool,
    write_parquet: bool,
    attribute: bool | None,
    use_s3_bucket: bool,
):
    check_database()

    monkeypatch.setenv("SDSSCORE_DIR", str(tmp_path / "sdsscore"))
    monkeypatch.delenv("SDSSCORE_LEGACY_DIR", raising=False)

    staging_dir = tmp_path / "staging"
    monkeypatch.setitem(
        jaeger.config["configuration"],
        "summary_files",
        {
            "write_yanny": write_yanny,
            "write_parquet": write_parquet,
            "use_s3_bucket": use_s3_bucket,
            "s3_staging_dir": str(staging_dir),
        },
    )

    design = Design(21637)
    design.configuration.write_to_database()
    design.configuration.write_summary_parquet = attribute

    configuration_id = design.configuration.configuration_id
    assert configuration_id is not None

    design.configuration.write_summary(flavour="F", headers={"rotator_angle": 1.5})

    yanny_path = pathlib.Path(
        design.configuration._get_summary_file_path(configuration_id, "APO", "F")
    )
    parquet_path = yanny_path.with_suffix(".parquet")
    staged_path = staging_dir / f"confSummaryF-{configuration_id}.parquet"

    # The configuration attribute overrides the configuration file.
    parquet_expected = write_parquet if attribute is None else attribute

    assert yanny_path.exists() is write_yanny
    assert parquet_path.exists() is parquet_expected
    assert staged_path.exists() is (parquet_expected and use_s3_bucket)

    if parquet_expected:
        df = polars.read_parquet(parquet_path)
        assert df.schema == polars.Schema(CONFSUMMARY_PARQUET_SCHEMA)
        assert df[0, "rotator_angle"] == 1.5
        assert df["flavour"].unique().to_list() == ["F"]

    if parquet_expected and use_s3_bucket:
        assert staged_path.read_bytes() == parquet_path.read_bytes()


async def test_write_summary_custom_path_not_staged(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
):
    check_database()

    staging_dir = tmp_path / "staging"
    monkeypatch.setitem(
        jaeger.config["configuration"],
        "summary_files",
        {"use_s3_bucket": True, "s3_staging_dir": str(staging_dir)},
    )

    design = Design(21637)
    design.configuration.write_to_database()
    design.configuration.write_summary(tmp_path / "confSummary.par")

    assert (tmp_path / "confSummary.parquet").exists()
    assert not staging_dir.exists()


async def test_design_too_replacement(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
):
    check_database()

    monkeypatch.setitem(
        jaeger.config["configuration"]["targets_of_opportunity"],
        "path",
        str(pathlib.Path(__file__).parent / "data/too_60431.parquet"),
    )
    monkeypatch.setitem(
        jaeger.config["configuration"]["targets_of_opportunity"],
        "replace",
        True,
    )

    design = Design(50323, use_targets_of_opportunity=True)

    assert design.configuration.fibre_data.height == 1500
    assert design.target_data.filter(polars.col.is_too).height == 2

    design.configuration.write_to_database()

    assert (
        opsdb.AssignmentToFocal.select().where(opsdb.AssignmentToFocal.replaced).count()
        == 2
    )

    confSummary_path = tmp_path / "confSummary.par"
    design.configuration.write_summary(confSummary_path)

    assert confSummary_path.exists()

    yn = yanny(str(confSummary_path))
    assert yn["FIBERMAP"]["too"].sum() == 2


async def test_design_too_proper_motions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
):
    check_database()

    # The targets in the test file do not have proper motions.
    too_path = tmp_path / "too.parquet"
    too_data = pathlib.Path(__file__).parent / "data/too_60431.parquet"
    polars.read_parquet(too_data).with_columns(
        pmra=polars.lit(100.0, dtype=polars.Float32),
        pmdec=polars.lit(-50.0, dtype=polars.Float32),
        epoch=polars.lit(2016.0, dtype=polars.Float32),
    ).write_parquet(too_path)

    too_config = jaeger.config["configuration"]["targets_of_opportunity"]
    monkeypatch.setitem(too_config, "path", str(too_path))
    monkeypatch.setitem(too_config, "replace", True)

    design = Design(50323, use_targets_of_opportunity=True)

    too_targets = design.target_data.filter(polars.col.is_too)
    assert too_targets["pmra"].to_list() == [100.0, 100.0]
    assert too_targets["pmdec"].to_list() == [-50.0, -50.0]


async def test_configuration_get_paths(mock_fps: MockFPS):
    check_database()

    design = Design(21637, fps=mock_fps)

    assert design.design_id == 21637

    from_destination = await design.configuration.get_paths()
    assert isinstance(from_destination, dict)

    assigned = design.configuration.fibre_data.filter(polars.col.assigned)
    assert assigned.height == 499

    on_target = design.configuration.fibre_data.filter(polars.col.on_target)
    assert on_target.height < 499

    reassigned = design.configuration.fibre_data.filter(polars.col.reassigned)
    assert reassigned.height > 0


@pytest.mark.parametrize("observatory", ["APO", "LCO"])
@pytest.mark.parametrize(
    "lunation,skybrightness",
    [("bright", 1.0), ("dark", 0.35)],
)
@pytest.mark.parametrize("fibre_type,index", [("Boss", 5), ("Apogee", 8)])
def test_magloss_interpolator(
    observatory: str,
    lunation: str,
    skybrightness: float,
    fibre_type: str,
    index: int,
):
    """The cached interpolator gives the same offsets as the coordio default."""

    mags = numpy.random.default_rng(42).uniform(5, 18, (50, 10))

    mag_limits = numpy.full(10, -999.0)
    mag_limits[index] = 16.0

    def get_offsets(**kwargs):
        return object_offset(
            mags,
            mag_limits,
            lunation,
            fibre_type,
            observatory,
            can_offset=numpy.ones(50, dtype=bool),
            skybrightness=skybrightness,
            offset_min_skybrightness=0.0,
            **kwargs,
        )

    interpolator = get_magloss_interpolator(lunation, observatory)
    assert get_magloss_interpolator(lunation, observatory) is interpolator

    expected = get_offsets()
    offsets = get_offsets(fmagloss=interpolator)

    assert (expected[0] != 0).any()
    for value, expected_value in zip(offsets, expected, strict=True):
        numpy.testing.assert_array_equal(value, expected_value)


def test_design_uses_magloss_interpolator(mocker):
    check_database()

    mocked = mocker.patch("jaeger.target.design.object_offset", wraps=object_offset)
    Design(21637, fps=MockFPS("APO"), create_configuration=False)

    assert mocked.call_count > 0
    for call in mocked.call_args_list:
        lunation, observatory = call.args[2], call.args[4]
        assert call.kwargs["fmagloss"] is get_magloss_interpolator(
            lunation, observatory
        )


def test_create_fibre_data_targets():
    """Targets are matched by hole and fibre type. Duplicates are not assigned."""

    check_database()

    fps = MockFPS("APO")
    design = Design(21637, fps=fps, create_configuration=False)

    targets = design.target_data.sort("hole_id")
    duplicated = targets[:2]
    invalid = targets[2, "hole_id"]

    design.target_data = polars.concat([targets, duplicated]).with_columns(
        offset_valid=polars.col.hole_id != invalid
    )

    fibre_data = Configuration(design, fps=fps).fibre_data
    assigned = fibre_data.filter(polars.col.assigned)

    assert fibre_data.height == 1500
    assert assigned.height == targets.height - 2
    assert not assigned["hole_id"].is_in(duplicated["hole_id"].to_list()).any()

    invalid_data = fibre_data.filter(polars.col.hole_id == invalid)
    assert invalid_data["assigned"].sum() == 1
    assert invalid_data.filter(polars.col.assigned)["valid"].to_list() == [False]

    # The target data has been copied to the right fibre.
    matched = assigned.join(targets, on=["hole_id", "fibre_type"], how="inner")
    assert matched.height == assigned.height
    assert (matched["catalogid"] == matched["catalogid_right"]).all()

    # The three fibres of an assigned positioner have the same alpha and beta.
    on_target = fibre_data.filter(polars.col.on_target)["positioner_id"].to_list()
    positions = (
        fibre_data.filter(polars.col.positioner_id.is_in(on_target))
        .group_by("positioner_id")
        .agg(polars.col("alpha", "beta").n_unique())
    )
    assert positions.height > 0
    assert (positions["alpha"] == 1).all()
    assert (positions["beta"] == 1).all()
