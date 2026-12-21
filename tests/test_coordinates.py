#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_coordinates.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

"""Tests for `jaeger.target.coordinates`."""

from __future__ import annotations

import numpy
import polars
import pytest

from coordio import Site
from coordio.defaults import POSITIONER_HEIGHT, getHoleOrient

from jaeger.target.coordinates import (
    apply_proper_motions,
    get_hole_orient,
    icrs_from_positioner_dataframe,
    positioner_from_icrs_dataframe,
    positioner_to_wok,
    wok_to_positioner,
)
from jaeger.target.tools import get_wok_data


EPOCH = 2460427.0
BORESIGHT = (213.7042, 53.08333)
FIBRE_TYPES = ["APOGEE", "BOSS", "Metrology"]
WAVELENGTHS = {"APOGEE": 16600.0, "BOSS": 5400.0, "Metrology": 6231.0}


@pytest.fixture(scope="module")
def positioner_data():
    """A data frame with the positioner coordinates for a few robots."""

    wok_data = get_wok_data("APO")[:10]

    rows = []
    for ii, (pid, hole_id) in enumerate(wok_data[["positionerID", "holeID"]].rows()):
        fibre_type = FIBRE_TYPES[ii % 3]
        rows.append(
            {
                "positioner_id": pid,
                "hole_id": hole_id,
                "fibre_type": fibre_type,
                "wavelength": WAVELENGTHS[fibre_type],
                "alpha": 10.0 + 30 * ii,
                "beta": 150.0 + ii,
            }
        )

    data = polars.DataFrame(rows)
    data = data.with_columns(polars.col.positioner_id.cast(polars.Int32))

    # The output data frames are sorted by positioner_id.
    yield data.sort("positioner_id")


# --- icrs_from_positioner_dataframe / positioner_from_icrs_dataframe ---------------


def test_icrs_from_positioner_no_boresight(positioner_data: polars.DataFrame):
    data = icrs_from_positioner_dataframe(positioner_data, "APO", epoch=EPOCH)

    assert data.height == positioner_data.height
    assert data["positioner_id"].is_sorted()

    for column in ["xwok", "ywok", "zwok", "xfocal", "yfocal"]:
        assert data[column].is_not_null().all()

    for column in ["ra_epoch", "dec_epoch", "ra_observed", "alt_observed"]:
        assert data[column].is_null().all()


def test_positioner_icrs_round_trip(positioner_data: polars.DataFrame):
    site = Site("APO")
    site.set_time(EPOCH)

    icrs_data = icrs_from_positioner_dataframe(
        positioner_data.to_dict(as_series=False),
        site,
        boresight=BORESIGHT,
        position_angle=10.0,
        focal_plane_scale=1.0001,
    )

    for column in ["ra_epoch", "dec_epoch", "ra_observed", "dec_observed"]:
        assert icrs_data[column].is_not_null().all()

    # All the targets are close to the boresight.
    assert (abs(icrs_data["dec_epoch"] - BORESIGHT[1]) < 2).all()

    icrs_input = icrs_data.select(
        "positioner_id",
        "hole_id",
        "fibre_type",
        "wavelength",
        ra_icrs=polars.col.ra_epoch,
        dec_icrs=polars.col.dec_epoch,
    )

    data = positioner_from_icrs_dataframe(
        icrs_input,
        BORESIGHT,
        "APO",
        epoch=EPOCH,
        position_angle=10.0,
        focal_plane_scale=1.0001,
    )

    # The optional columns are added.
    for column in ["pmra", "pmdec", "parallax", "delta_ra", "delta_dec"]:
        assert (data[column] == 0).all()

    # The round trip is accurate to ~0.01 degrees (about 1 micron in the arms).
    numpy.testing.assert_allclose(data["alpha"], positioner_data["alpha"], atol=0.01)
    numpy.testing.assert_allclose(data["beta"], positioner_data["beta"], atol=0.01)

    for column in ["xwok", "ywok", "xfocal", "yfocal"]:
        numpy.testing.assert_allclose(data[column], icrs_data[column], atol=0.01)


def test_positioner_from_icrs_offsets(positioner_data: polars.DataFrame):
    icrs_data = icrs_from_positioner_dataframe(
        positioner_data,
        "APO",
        boresight=BORESIGHT,
        epoch=EPOCH,
    )

    icrs_input = icrs_data.select(
        "positioner_id",
        "hole_id",
        "fibre_type",
        "wavelength",
        ra_icrs=polars.col.ra_epoch,
        dec_icrs=polars.col.dec_epoch,
    )

    no_offset = positioner_from_icrs_dataframe(
        icrs_input, BORESIGHT, "APO", epoch=EPOCH
    )

    # Null offsets are treated as zero.
    with_nulls = positioner_from_icrs_dataframe(
        icrs_input.with_columns(delta_ra=polars.lit(None, dtype=polars.Float32)),
        BORESIGHT,
        "APO",
        epoch=EPOCH,
    )
    numpy.testing.assert_allclose(with_nulls["alpha"], no_offset["alpha"])

    # A 10 arcsec offset in declination.
    offset = positioner_from_icrs_dataframe(
        icrs_input.with_columns(delta_dec=polars.lit(10.0)),
        BORESIGHT,
        "APO",
        epoch=EPOCH,
    )

    numpy.testing.assert_allclose(
        offset["dec_offset"] - no_offset["dec_offset"],
        10 / 3600.0,
        rtol=1e-6,
    )
    assert not numpy.allclose(offset["alpha"], no_offset["alpha"])


@pytest.mark.parametrize(
    "function,columns",
    [
        (icrs_from_positioner_dataframe, ["alpha", "beta"]),
        (positioner_from_icrs_dataframe, ["ra_icrs", "dec_icrs"]),
    ],
)
def test_coordinates_missing_columns(function, columns: list[str]):
    data = polars.DataFrame(
        {
            "positioner_id": [1],
            "hole_id": ["R0C1"],
            "fibre_type": ["BOSS"],
            "wavelength": [5400.0],
        }
    )

    if function is icrs_from_positioner_dataframe:
        args = (data, "APO")
    else:
        args = (data, BORESIGHT, "APO")

    with pytest.raises(ValueError, match="data must contain columns"):
        function(*args, epoch=EPOCH)

    # Null values in the required columns.
    data = data.with_columns(polars.lit(None, dtype=polars.Float64).alias(columns[0]))
    data = data.with_columns(polars.lit(1.0).alias(columns[1]))

    if function is icrs_from_positioner_dataframe:
        args = (data, "APO")
    else:
        args = (data, BORESIGHT, "APO")

    with pytest.raises(ValueError, match="Missing values"):
        function(*args, epoch=EPOCH)


def test_coordinates_no_epoch(positioner_data: polars.DataFrame):
    site = Site("APO")
    site.time = None

    with pytest.raises(ValueError, match="Site epoch must be set"):
        icrs_from_positioner_dataframe(positioner_data, site)

    icrs_input = positioner_data.select(
        "positioner_id",
        "hole_id",
        "fibre_type",
        "wavelength",
        ra_icrs=polars.lit(BORESIGHT[0]),
        dec_icrs=polars.lit(BORESIGHT[1]),
    )

    with pytest.raises(ValueError, match="Site epoch must be set"):
        positioner_from_icrs_dataframe(icrs_input, BORESIGHT, site)


# --- wok_to_positioner / positioner_to_wok -----------------------------------------


@pytest.mark.parametrize("fibre_type", FIBRE_TYPES)
def test_wok_positioner_round_trip(fibre_type: str):
    wok_data = get_wok_data("APO")
    hole_id = wok_data[100, "holeID"]

    wok, tangent = positioner_to_wok(hole_id, "APO", fibre_type, 45.0, 160.0)

    assert wok.shape == (3,)
    assert tangent.shape == (3,)
    assert tangent[2] == 0

    # The hole position is close to the wok coordinates.
    hole_xwok = wok_data[100, "xWok"]
    assert abs(wok[0] - hole_xwok) < 25

    positioner, tangent_back = wok_to_positioner(
        hole_id,
        "APO",
        fibre_type,
        wok[0],
        wok[1],
        wok[2],
        wok_data=wok_data,
    )

    numpy.testing.assert_allclose(positioner, [45.0, 160.0], atol=1e-5)
    numpy.testing.assert_allclose(tangent_back[:2], tangent[:2], atol=1e-5)


def test_wok_to_positioner_default_height():
    hole_id = get_wok_data("APO")[0, "holeID"]

    wok, _ = positioner_to_wok(hole_id, "APO", "BOSS", 90.0, 170.0)

    # Using the default positioner height gives almost the same result.
    positioner, _ = wok_to_positioner(hole_id, "APO", "BOSS", wok[0], wok[1])
    numpy.testing.assert_allclose(positioner, [90.0, 170.0], atol=0.1)
    assert POSITIONER_HEIGHT > 0


@pytest.mark.parametrize("function", [wok_to_positioner, positioner_to_wok])
def test_wok_positioner_invalid_fibre_type(function):
    hole_id = get_wok_data("APO")[0, "holeID"]

    with pytest.raises(ValueError, match="fibre type"):
        function(hole_id, "APO", "BAD", 0.0, 0.0)


@pytest.mark.xfail(
    reason="get_hole_orient() calls itself instead of coordio's getHoleOrient "
    "(target/coordinates.py:423) and raises RecursionError.",
    strict=True,
)
def test_get_hole_orient():
    hole_id = get_wok_data("APO")[0, "holeID"]

    result = get_hole_orient("APO", hole_id)
    numpy.testing.assert_allclose(result, getHoleOrient("APO", hole_id))


# --- apply_proper_motions ----------------------------------------------------------


def test_apply_proper_motions():
    jyear_2000 = 2000.0
    jd_2010 = 2455197.5  # ~2010.0

    data = polars.DataFrame(
        {
            "ra": [10.0, 20.0, numpy.nan, 40.0],
            "dec": [-10.0, 20.0, 30.0, 40.0],
            "pmra": [100.0, 0.0, 1000.0, 1000.0],
            "pmdec": [-100.0, 0.0, 1000.0, 1000.0],
            "epoch": [jyear_2000, jyear_2000, jyear_2000, None],
        }
    )

    result = apply_proper_motions(data, epoch=jd_2010)

    assert result.columns == ["ra", "dec", "epoch"]
    assert result.height == 4
    assert (result["epoch"] == jd_2010).all()

    # The first target moves ~1 arcsec in dec in 10 years.
    assert result[0, "dec"] - (-10.0) == pytest.approx(-1 / 3600, rel=0.01)
    assert result[0, "ra"] > 10.0

    # No proper motion.
    assert result[1, "ra"] == pytest.approx(20.0)
    assert result[1, "dec"] == pytest.approx(20.0)

    # A missing epoch ignores the proper motions.
    assert result[3, "ra"] == pytest.approx(40.0)
    assert result[3, "dec"] == pytest.approx(40.0)

    # The input is not modified.
    assert data[0, "pmra"] == 100.0


def test_apply_proper_motions_no_optional_columns():
    data = polars.DataFrame({"ra": [10.0, 20.0], "dec": [-10.0, 20.0]})

    result = apply_proper_motions(data)

    numpy.testing.assert_allclose(result["ra"], data["ra"])
    numpy.testing.assert_allclose(result["dec"], data["dec"])
