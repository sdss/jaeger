#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: test_skies.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import json
import os
import pathlib
import shutil
import threading

from typing import TYPE_CHECKING

import numpy
import polars
import pytest
from astropy import units as uu
from astropy.table import Table
from cdshealpix.nested import healpix_to_lonlat, lonlat_to_healpix

import jaeger
from jaeger.target import Configuration
from jaeger.target.configuration import ManualConfiguration
from jaeger.target.skies import SKY_CATEGORY, SKY_PROGRAM, assign_skies, is_valid_sky
from jaeger.target.tools import (
    _read_confSummary_raw,
    copy_summary_file,
    get_confSummaryS_path,
    get_wok_data,
    link_confSummaryS,
)


if TYPE_CHECKING:
    from jaeger.testing import MockFPS


TEST_CONFSUMMARY = pathlib.Path(__file__).parent / "data/confSummary-test.par"

ORDER = 10
CHUNK_ORDER = 4
SHIFT = 2 * (ORDER - CHUNK_ORDER)
N_PIXELS = 4 ** (ORDER - CHUNK_ORDER)

CARTON = "ops_sky_apogee_best_unassigned"


def _chunk_centre(chunk: int) -> tuple[float, float]:
    lon, lat = healpix_to_lonlat(numpy.array([chunk], dtype=numpy.uint64), CHUNK_ORDER)
    return float(lon.deg[0]), float(lat.deg[0])


def _get_pixels(ra, dec, order: int = ORDER) -> numpy.ndarray:
    ra = numpy.atleast_1d(ra)
    dec = numpy.atleast_1d(dec)
    pixels = lonlat_to_healpix(ra * uu.deg, dec * uu.deg, order)
    return pixels.astype(numpy.uint64)


def write_skies_mask(
    path: pathlib.Path,
    chunks: dict[int, numpy.ndarray | bool],
) -> pathlib.Path:
    """Writes a skies mask with the same format as ``sdss-skies mask``.

    ``chunks`` maps each chunk to a boolean array with the valid pixels in the
    chunk, or to `True` or `False` if all or none of the pixels are valid (which
    are stored with an empty mask).

    """

    rows = []
    for chunk, valid in sorted(chunks.items()):
        if isinstance(valid, bool):
            n_valid = N_PIXELS if valid else 0
            mask = b""
        else:
            assert len(valid) == N_PIXELS
            n_valid = int(valid.sum())
            mask = numpy.packbits(valid, bitorder="little").tobytes()
        rows.append((ORDER, CHUNK_ORDER, chunk, n_valid, mask))

    metadata = {
        "order": ORDER,
        "chunk_order": CHUNK_ORDER,
        "bit_order": "little",
        "fibre_radius": 1.0,
        "complete": False,
    }

    polars.DataFrame(
        rows,
        schema={
            "order": polars.UInt8,
            "chunk_order": polars.UInt8,
            "chunk": polars.UInt64,
            "n_valid": polars.UInt64,
            "mask": polars.Binary,
        },
        orient="row",
    ).write_parquet(path, metadata={"sdss_skies": json.dumps(metadata)})

    return path


def _get_candidates(fibermap) -> numpy.ndarray:
    """Returns the indices of the fibres that can be assigned a sky."""

    return numpy.flatnonzero(
        (fibermap["assigned"] == 0)
        & (fibermap["on_target"] == 0)
        & (fibermap["fiberType"] == "APOGEE")
        & (fibermap["fiberId"] > 0)
        & (fibermap["ra"] >= 0)
        & (fibermap["dec"] > -999)
    )


def _mask_for_positions(ra, dec, valid) -> dict[int, numpy.ndarray | bool]:
    """Creates mask chunks in which only the pixels of the valid positions are set."""

    pixels = _get_pixels(ra, dec)
    chunks = pixels >> numpy.uint64(SHIFT)

    mask_chunks: dict[int, numpy.ndarray | bool] = {}
    for chunk in numpy.unique(chunks):
        bits = numpy.zeros(N_PIXELS, dtype=bool)
        selected = (chunks == chunk) & valid
        bits[(pixels[selected] - (chunk << numpy.uint64(SHIFT))).astype(int)] = True
        mask_chunks[int(chunk)] = bits

    return mask_chunks


@pytest.fixture()
def random_mask(tmp_path: pathlib.Path):
    """A mask with random valid pixels in two chunks plus an all- and none-valid one."""

    rng = numpy.random.default_rng(42)

    chunks: dict[int, numpy.ndarray | bool] = {
        1000: rng.random(N_PIXELS) > 0.5,
        1001: rng.random(N_PIXELS) > 0.2,
        1002: True,
        1003: False,
    }

    path = write_skies_mask(tmp_path / "skies_mask.parquet", chunks)

    yield path, chunks


def test_is_valid_sky(random_mask):
    path, chunks = random_mask

    rng = numpy.random.default_rng(1)

    # Random pixels in each chunk, plus some in chunks that are not in the mask.
    test_chunks = list(chunks) + [2000, 2001]
    pixels = numpy.concatenate(
        [
            (numpy.uint64(chunk) << numpy.uint64(SHIFT))
            + rng.integers(0, N_PIXELS, 200).astype(numpy.uint64)
            for chunk in test_chunks
        ]
    )
    lon, lat = healpix_to_lonlat(pixels, ORDER)

    # Shuffle so that the chunks are not contiguous.
    order = rng.permutation(len(pixels))
    pixels = pixels[order]
    ra = lon.deg[order]
    dec = lat.deg[order]

    expected = numpy.zeros(len(pixels), dtype=bool)
    for ii, pixel in enumerate(pixels):
        chunk = int(pixel >> numpy.uint64(SHIFT))
        if chunk not in chunks:
            continue
        valid = chunks[chunk]
        if isinstance(valid, bool):
            expected[ii] = valid
        else:
            expected[ii] = valid[int(pixel - (numpy.uint64(chunk) << SHIFT))]

    result = is_valid_sky(ra, dec, path)

    assert result.dtype == bool
    numpy.testing.assert_array_equal(result, expected)

    # Sanity checks on the test itself.
    assert expected.any() and not expected.all()


def test_is_valid_sky_scalar(random_mask):
    path, _ = random_mask

    ra, dec = _chunk_centre(1002)
    numpy.testing.assert_array_equal(is_valid_sky(ra, dec, path), [True])

    ra, dec = _chunk_centre(1003)
    numpy.testing.assert_array_equal(is_valid_sky(ra, dec, path), [False])


def test_is_valid_sky_empty(random_mask):
    path, _ = random_mask

    assert len(is_valid_sky([], [], path)) == 0


def test_is_valid_sky_file_not_found(tmp_path: pathlib.Path):
    with pytest.raises(FileNotFoundError):
        is_valid_sky([10.0], [20.0], tmp_path / "missing.parquet")


def test_is_valid_sky_bad_mask_size(tmp_path: pathlib.Path):
    path = tmp_path / "bad_mask.parquet"

    polars.DataFrame(
        {
            "order": [ORDER],
            "chunk_order": [CHUNK_ORDER],
            "chunk": [1000],
            "n_valid": [10],
            "mask": [b"\x01\x02"],
        },
        schema_overrides={
            "order": polars.UInt8,
            "chunk_order": polars.UInt8,
            "chunk": polars.UInt64,
            "n_valid": polars.UInt64,
        },
    ).write_parquet(path)

    ra, dec = _chunk_centre(1000)
    with pytest.raises(ValueError, match="Invalid mask size"):
        is_valid_sky(ra, dec, path)


def test_assign_skies(tmp_path: pathlib.Path):
    _, fibermap_raw = _read_confSummary_raw(TEST_CONFSUMMARY)
    fibermap = Table(fibermap_raw)
    original = fibermap.copy()

    candidates = _get_candidates(fibermap)
    assert len(candidates) > 0

    # Make every other candidate a valid sky.
    valid = numpy.arange(len(candidates)) % 2 == 0
    ra = numpy.asarray(fibermap["ra"][candidates])
    dec = numpy.asarray(fibermap["dec"][candidates])

    # Positions that share a pixel with a valid sky are also valid skies.
    pixels = _get_pixels(ra, dec)
    valid = numpy.isin(pixels, pixels[valid])

    mask_path = write_skies_mask(
        tmp_path / "mask.parquet",
        _mask_for_positions(ra, dec, valid),
    )

    n_skies = assign_skies(fibermap, mask_path, CARTON)
    assert n_skies == valid.sum()

    sky_indices = candidates[valid]
    assert (fibermap["firstcarton"][sky_indices] == CARTON).all()
    assert (fibermap["program"][sky_indices] == SKY_PROGRAM).all()
    assert (fibermap["category"][sky_indices] == SKY_CATEGORY).all()

    # All other fibres and columns are not modified.
    not_sky = numpy.ones(len(fibermap), dtype=bool)
    not_sky[sky_indices] = False
    for column in fibermap.colnames:
        if column in ["firstcarton", "program", "category"]:
            numpy.testing.assert_array_equal(
                fibermap[column][not_sky],
                original[column][not_sky],
            )
        else:
            numpy.testing.assert_array_equal(fibermap[column], original[column])


def test_assign_skies_no_candidates(tmp_path: pathlib.Path):
    _, fibermap_raw = _read_confSummary_raw(TEST_CONFSUMMARY)
    fibermap = Table(fibermap_raw)
    fibermap["assigned"] = 1

    # The mask is not read if there are no candidates.
    assert assign_skies(fibermap, tmp_path / "missing.parquet", CARTON) == 0


@pytest.mark.parametrize(
    "name,expected",
    [
        ("confSummary-1234.par", "confSummaryS-1234.par"),
        ("confSummaryF-1234.par", "confSummaryFS-1234.par"),
        ("confSummary-1234.parquet", "confSummaryS-1234.parquet"),
        ("confSummaryF-1234.parquet", "confSummaryFS-1234.parquet"),
    ],
)
def test_get_confSummaryS_path(name: str, expected: str):
    path = pathlib.Path("/a/b") / name

    assert get_confSummaryS_path(path) == pathlib.Path("/a/b") / expected
    assert get_confSummaryS_path(str(path)) == pathlib.Path("/a/b") / expected


@pytest.mark.parametrize("name", ["confSummaryS-1234.par", "other-1234.par"])
def test_get_confSummaryS_path_invalid(name: str):
    with pytest.raises(ValueError):
        get_confSummaryS_path(name)


def test_link_confSummaryS(tmp_path: pathlib.Path):
    path = tmp_path / "confSummaryF-1234.par"
    path.write_text("test")

    link = link_confSummaryS(path)

    assert link == tmp_path / "confSummaryFS-1234.par"
    assert link.is_symlink()
    assert os.readlink(link) == path.name  # Relative link.
    assert link.read_text() == "test"

    # Replaces an existing link or file.
    link.unlink()
    link.write_text("old")
    link_confSummaryS(path)
    assert link.is_symlink()
    assert link.read_text() == "test"

    link_confSummaryS(path)
    assert link.is_symlink()

    assert not any(p.name.endswith(".tmp") for p in tmp_path.iterdir())


@pytest.mark.parametrize("original_linked", [True, False])
def test_copy_summary_file_link(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    original_linked: bool,
):
    monkeypatch.setenv("SDSSCORE_DIR", str(tmp_path / "sdsscore"))
    monkeypatch.setitem(jaeger.config, "observatory", "APO")
    monkeypatch.setitem(
        jaeger.config["configuration"],
        "summary_files",
        {"write_parquet": True, "use_s3_bucket": False},
    )

    orig_path = pathlib.Path(Configuration._get_summary_file_path(1, "APO", "F"))
    orig_path.parent.mkdir(parents=True)
    shutil.copyfile(TEST_CONFSUMMARY, orig_path)

    if original_linked:
        link_confSummaryS(orig_path)

    copy_summary_file(1, 2, 100, "F")

    new_path = pathlib.Path(Configuration._get_summary_file_path(2, "APO", "F"))
    new_S = get_confSummaryS_path(new_path)
    new_parquet_S = get_confSummaryS_path(new_path.with_suffix(".parquet"))

    assert new_S.is_symlink() is original_linked
    assert new_parquet_S.is_symlink() is original_linked

    if original_linked:
        assert os.readlink(new_S) == new_path.name
        assert new_parquet_S.resolve() == new_path.with_suffix(".parquet").resolve()


# Position near which the fibres of the manual configuration are placed.
FIELD_CHUNK = 1000


@pytest.fixture()
def manual_configuration(mock_fps: MockFPS):
    """A manual configuration with sky coordinates for the unassigned fibres."""

    wok_data = get_wok_data("APO")
    positions: dict[int, tuple[float | None, float | None]] = {
        pid: (10.0, 170.0) for pid in wok_data["positionerID"]
    }

    configuration = ManualConfiguration(positions, "APO", fps=mock_fps)
    configuration.configuration_id = 1234

    # The manual configuration does not have sky coordinates without a field
    # centre, so we add them around the centre of a mask chunk.
    rng = numpy.random.default_rng(10)
    ra0, dec0 = _chunk_centre(FIELD_CHUNK)

    n_fibres = configuration.fibre_data.height
    configuration.fibre_data = configuration.fibre_data.with_columns(
        ra_epoch=polars.Series(ra0 + rng.uniform(-0.5, 0.5, n_fibres)),
        dec_epoch=polars.Series(dec0 + rng.uniform(-0.5, 0.5, n_fibres)),
    )

    yield configuration


@pytest.fixture()
def summary_config(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path):
    """Sets the summary files configuration and returns the mask path."""

    sdsscore_dir = tmp_path / "sdsscore"
    staging_dir = tmp_path / "staging"

    monkeypatch.setenv("SDSSCORE_DIR", str(sdsscore_dir))
    monkeypatch.delenv("SDSSCORE_LEGACY_DIR", raising=False)

    # A mask in which all pixels in the field chunk and its neighbours have random
    # validity.
    rng = numpy.random.default_rng(5)
    ra0, dec0 = _chunk_centre(FIELD_CHUNK)
    ra_grid, dec_grid = numpy.meshgrid(
        numpy.linspace(ra0 - 1, ra0 + 1, 41),
        numpy.linspace(dec0 - 1, dec0 + 1, 41),
    )
    chunks = numpy.unique(
        _get_pixels(ra_grid.ravel(), dec_grid.ravel()) >> numpy.uint64(SHIFT)
    )
    mask_path = write_skies_mask(
        tmp_path / "skies_mask.parquet",
        {int(chunk): rng.random(N_PIXELS) > 0.5 for chunk in chunks},
    )

    summary_files = {
        "write_yanny": True,
        "write_parquet": True,
        "use_s3_bucket": True,
        "s3_staging_dir": str(staging_dir),
        "assign_skies": False,
        "skies_mask": str(mask_path),
        "skies_carton": CARTON,
    }
    monkeypatch.setitem(jaeger.config["configuration"], "summary_files", summary_files)

    # The configuration stores a copy of the dictionary. Yield that copy so that
    # the tests can modify it.
    yield jaeger.config["configuration"]["summary_files"]


def _summary_paths(flavour: str):
    yanny_path = pathlib.Path(
        Configuration._get_summary_file_path(1234, "APO", flavour)
    )
    parquet_path = yanny_path.with_suffix(".parquet")

    return yanny_path, parquet_path


@pytest.mark.parametrize("use_async", [False, True])
@pytest.mark.parametrize("flavour", ["", "F"])
@pytest.mark.parametrize(
    "config_value,attribute,argument,expected",
    [
        (False, None, None, False),
        (True, None, None, True),
        (False, True, None, True),
        (True, False, None, False),
        (False, False, True, True),
        (True, True, False, False),
    ],
)
async def test_write_summary_assign_skies(
    manual_configuration: ManualConfiguration,
    summary_config: dict,
    flavour: str,
    config_value: bool,
    attribute: bool | None,
    argument: bool | None,
    expected: bool,
    use_async: bool,
):
    summary_config["assign_skies"] = config_value
    manual_configuration.assign_skies = attribute

    if use_async:
        await manual_configuration.write_summary_async(
            flavour=flavour,
            assign_skies=argument,
        )
    else:
        manual_configuration.write_summary(flavour=flavour, assign_skies=argument)

    yanny_path, parquet_path = _summary_paths(flavour)
    assert yanny_path.exists() and parquet_path.exists()

    yanny_S = get_confSummaryS_path(yanny_path)
    parquet_S = get_confSummaryS_path(parquet_path)
    assert yanny_S.name == f"confSummary{flavour}S-1234.par"

    assert yanny_S.is_symlink() is expected
    assert parquet_S.is_symlink() is expected

    if expected:
        assert os.readlink(yanny_S) == yanny_path.name
        assert os.readlink(parquet_S) == parquet_path.name

    # The S links are never staged for S3.
    staging_dir = pathlib.Path(summary_config["s3_staging_dir"])
    assert sorted(p.name for p in staging_dir.iterdir()) == [
        f"confSummary{flavour}-1234.parquet"
    ]

    # Check the assigned skies in both files.
    _, fibermap = _read_confSummary_raw(yanny_path)
    df = polars.read_parquet(parquet_path)

    yanny_skies = fibermap["firstcarton"] == CARTON
    parquet_skies = df["firstcarton"] == CARTON

    assert yanny_skies.sum() == parquet_skies.sum()
    assert bool(yanny_skies.sum() > 0) is expected

    if expected:
        candidates = _get_candidates(fibermap)
        valid = is_valid_sky(
            fibermap["ra"][candidates],
            fibermap["dec"][candidates],
            summary_config["skies_mask"],
        )
        assert valid.any() and not valid.all()

        numpy.testing.assert_array_equal(
            numpy.flatnonzero(yanny_skies),
            candidates[valid],
        )
        assert (fibermap["program"][yanny_skies] == SKY_PROGRAM).all()
        assert (fibermap["category"][yanny_skies] == SKY_CATEGORY).all()

        df_skies = df.filter(parquet_skies)
        assert (df_skies["program"] == SKY_PROGRAM).all()
        assert (df_skies["category"] == SKY_CATEGORY).all()
        assert (df_skies["fiberType"] == "APOGEE").all()


@pytest.mark.parametrize("skies_mask", [None, "missing.parquet"])
async def test_write_summary_assign_skies_fails(
    manual_configuration: ManualConfiguration,
    summary_config: dict,
    tmp_path: pathlib.Path,
    skies_mask: str | None,
):
    summary_config["skies_mask"] = str(tmp_path / skies_mask) if skies_mask else None

    manual_configuration.write_summary(assign_skies=True)

    # The summary files are written without skies, and without links.
    yanny_path, parquet_path = _summary_paths("")
    assert yanny_path.exists() and parquet_path.exists()

    assert not get_confSummaryS_path(yanny_path).exists()
    assert not get_confSummaryS_path(parquet_path).exists()

    df = polars.read_parquet(parquet_path)
    assert (df["firstcarton"] != CARTON).all()


async def test_write_summary_assign_skies_removes_stale_link(
    manual_configuration: ManualConfiguration,
    summary_config: dict,
):
    manual_configuration.write_summary(assign_skies=True)

    yanny_path, parquet_path = _summary_paths("")
    assert get_confSummaryS_path(yanny_path).is_symlink()
    assert get_confSummaryS_path(parquet_path).is_symlink()

    # Rewriting the file without skies removes the links.
    manual_configuration.write_summary(assign_skies=False, overwrite=True)

    assert not get_confSummaryS_path(yanny_path).exists()
    assert not get_confSummaryS_path(parquet_path).exists()
    assert not get_confSummaryS_path(yanny_path).is_symlink()


async def test_write_summary_assign_skies_keeps_regular_S_file(
    manual_configuration: ManualConfiguration,
    summary_config: dict,
):
    yanny_path, _ = _summary_paths("")
    yanny_S = get_confSummaryS_path(yanny_path)
    yanny_S.parent.mkdir(parents=True)
    yanny_S.write_text("generated elsewhere")

    manual_configuration.write_summary(assign_skies=False)

    assert yanny_S.read_text() == "generated elsewhere"


async def test_write_summary_assign_skies_custom_path(
    manual_configuration: ManualConfiguration,
    summary_config: dict,
    tmp_path: pathlib.Path,
):
    path = tmp_path / "custom" / "confSummary-1234.par"

    manual_configuration.write_summary(path, assign_skies=True)

    # Skies are assigned but the links are only created in $SDSSCORE_DIR.
    _, fibermap = _read_confSummary_raw(path)
    assert (fibermap["firstcarton"] == CARTON).any()

    assert not get_confSummaryS_path(path).exists()
    assert not get_confSummaryS_path(path.with_suffix(".parquet")).exists()


async def test_write_summary_async_runs_in_executor(
    monkeypatch: pytest.MonkeyPatch,
    manual_configuration: ManualConfiguration,
    summary_config: dict,
):
    threads: list[int] = []

    def assign_skies_wrapper(*args, **kwargs):
        threads.append(threading.get_ident())
        return assign_skies(*args, **kwargs)

    monkeypatch.setattr(
        "jaeger.target.configuration.assign_skies_to_fibermap",
        assign_skies_wrapper,
    )

    await manual_configuration.write_summary_async(assign_skies=True)

    # The mask is checked in a thread other than the one running the event loop.
    assert len(threads) == 1
    assert threads[0] != threading.get_ident()

    yanny_path, parquet_path = _summary_paths("")
    assert get_confSummaryS_path(yanny_path).is_symlink()
    assert get_confSummaryS_path(parquet_path).is_symlink()

    df = polars.read_parquet(parquet_path)
    assert (df["firstcarton"] == CARTON).any()


async def test_write_summary_async_matches_sync(
    manual_configuration: ManualConfiguration,
    summary_config: dict,
    tmp_path: pathlib.Path,
):
    sync_path = tmp_path / "sync" / "confSummary-1234.par"
    async_path = tmp_path / "async" / "confSummary-1234.par"

    headers = {"obstime": "Mon Dec 21 00:00:00 2026", "MJD": 61395}

    manual_configuration.write_summary(sync_path, headers=headers, assign_skies=True)
    await manual_configuration.write_summary_async(
        async_path,
        headers=headers,
        assign_skies=True,
    )

    sync_df = polars.read_parquet(sync_path.with_suffix(".parquet"))
    async_df = polars.read_parquet(async_path.with_suffix(".parquet"))

    assert (sync_df["firstcarton"] == CARTON).any()
    assert sync_df.equals(async_df)


async def test_write_summary_async_assign_skies_fails(
    manual_configuration: ManualConfiguration,
    summary_config: dict,
    tmp_path: pathlib.Path,
):
    summary_config["skies_mask"] = str(tmp_path / "missing.parquet")

    await manual_configuration.write_summary_async(assign_skies=True)

    yanny_path, parquet_path = _summary_paths("")
    assert yanny_path.exists() and parquet_path.exists()

    assert not get_confSummaryS_path(yanny_path).exists()
    assert not get_confSummaryS_path(parquet_path).exists()
