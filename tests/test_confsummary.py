#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-20
# @Filename: test_confsummary.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import pathlib
import shutil

import numpy
import polars
import pyarrow.parquet
import pytest

import jaeger
from jaeger.exceptions import JaegerError
from jaeger.target import Configuration
from jaeger.target.schemas import (
    CONFSUMMARY_FIBER_MAP_SCHEMA,
    CONFSUMMARY_PARQUET_MANTISSA_BITS,
    CONFSUMMARY_PARQUET_ROUNDED_COLUMNS,
    CONFSUMMARY_PARQUET_SCHEMA,
)
from jaeger.target.tools import (
    _read_confSummary_raw,
    confSummary_to_dataframe,
    copy_summary_file,
    get_confSummary_staging_path,
    round_confSummary_dataframe,
    round_float_mantissa,
    stage_confSummary_parquet,
    write_confSummary_parquet,
)


TEST_CONFSUMMARY = pathlib.Path(__file__).parent / "data/confSummary-test.par"

FVC_COLUMNS = [
    "rotator_angle",
    "fvc_centroid_method",
    "fvc_rms",
    "fvc_90_perc",
    "fvc_percent_reached",
    "fvc_image_path",
]


@pytest.fixture()
def staging_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path):
    staging = tmp_path / "staging"

    monkeypatch.setitem(
        jaeger.config["configuration"],
        "summary_files",
        {
            "write_yanny": True,
            "write_parquet": True,
            "use_s3_bucket": True,
            "s3_staging_dir": str(staging),
        },
    )

    yield staging


def _get_test_dataframe(header_updates: dict | None = None, flavour: str = ""):
    header, fibermap = _read_confSummary_raw(TEST_CONFSUMMARY)
    header.update(header_updates or {})

    return confSummary_to_dataframe(header, fibermap, flavour=flavour)


def test_confSummary_to_dataframe():
    df = _get_test_dataframe()

    assert df.height == 1500
    assert df.schema == polars.Schema(CONFSUMMARY_PARQUET_SCHEMA)

    assert df["configuration_id"].unique().to_list() == [26]
    assert df["observatory"].unique().to_list() == ["APO"]
    assert df["instruments"].unique().to_list() == ["BOSS APOGEE"]

    # The header columns go first, with flavour after configuration_id. The
    # flavour of a normal confSummary is an empty string, not null.
    assert df.columns[:3] == ["configuration_id", "flavour", "robostrategy_run"]
    assert df.columns[-1] == CONFSUMMARY_FIBER_MAP_SCHEMA[-1][0]
    assert df["flavour"].unique().to_list() == [""]

    # Sorted by positionerId and fiberType.
    assert df.equals(df.sort(["positionerId", "fiberType"]))

    # The FVC keywords are not in the confSummary file so they are null.
    for column in FVC_COLUMNS:
        assert df[column].is_null().all()

    # Columns missing in the old test file are null.
    assert df["too"].is_null().all()


def test_confSummary_to_dataframe_nulls():
    df = _get_test_dataframe(
        {
            "robostrategy_run": "NA",
            "fvc_centroid_method": "?",
            "rotator_angle": -999.0,
            "fvc_image_path": "",
        }
    )

    for column, dtype in df.schema.items():
        if dtype.is_numeric():
            assert not (df[column] == -999).any(), column
            if dtype.is_float():
                assert not df[column].is_nan().any(), column
        elif dtype == polars.String and column != "flavour":
            assert not (df[column] == "").any(), column

    # Values that indicate missing data in the Yanny file.
    _, yanny_fibermap = _read_confSummary_raw(TEST_CONFSUMMARY)
    unassigned = yanny_fibermap["catalogid"] == -999
    assert unassigned.sum() > 0
    assert df["catalogid"].is_null().sum() == unassigned.sum()

    assert df["parent_configuration"].is_null().all()
    assert df["robostrategy_run"].is_null().all()
    assert df["fvc_centroid_method"].is_null().all()
    assert df["rotator_angle"].is_null().all()
    assert df["fvc_image_path"].is_null().all()

    # Metrology fibres do not have a spectrograph.
    metrology = df.filter(polars.col.fiberType == "METROLOGY")
    assert metrology["spectrographId"].is_null().all()

    # The u magnitude is always -999 and becomes a null inside the array.
    mag = df["mag"].to_numpy()
    assert numpy.isnan(mag[:, 0]).all()
    assert not (mag == -999).any()


def _mantissa_low_bits(values: polars.Series, bits: int) -> numpy.ndarray:
    """Returns the mantissa bits that should be zero after rounding."""

    array = values.drop_nulls().to_numpy().astype(numpy.float64)
    as_int = array[numpy.isfinite(array)].view(numpy.uint64)

    return as_int & numpy.uint64((1 << (52 - bits)) - 1)


@pytest.mark.parametrize("bits", [1, 20, 36, 51])
def test_round_float_mantissa(bits: int):
    rng = numpy.random.default_rng(42)
    values = polars.Series("x", rng.uniform(-400, 400, 1000))

    rounded = round_float_mantissa(values, bits)

    assert rounded.name == "x"
    assert rounded.dtype == polars.Float64
    assert (_mantissa_low_bits(rounded, bits) == 0).all()

    # The error is at most half a unit in the last kept bit.
    rel_error = ((rounded - values) / values).abs()
    assert rel_error.max() <= 2.0 ** -(bits + 1)  # type: ignore

    # Rounding is idempotent.
    assert round_float_mantissa(rounded, bits).equals(rounded)


def test_round_float_mantissa_special_values():
    values = polars.Series(
        "x",
        [1.1, None, float("nan"), float("inf"), -float("inf"), 0.0, -999.0, 143.1],
        nan_to_null=False,
    )

    rounded = round_float_mantissa(values, 36)

    assert rounded.is_null().to_list() == values.is_null().to_list()
    assert rounded[2] is not None and numpy.isnan(rounded[2])
    assert rounded[3] == float("inf")
    assert rounded[4] == -float("inf")
    assert rounded[5] == 0.0
    assert rounded[6] == -999.0  # Exactly representable values do not change.
    assert rounded[0] != 1.1
    assert rounded[0] == pytest.approx(1.1, rel=2.0**-37)


def test_round_float_mantissa_carry():
    # The largest float64 below 2 rounds up to exactly 2.
    values = polars.Series("x", [numpy.nextafter(2.0, 0.0)])
    assert round_float_mantissa(values, 36).to_list() == [2.0]


def test_round_float_mantissa_no_change():
    values = polars.Series("x", [1.1, None])
    assert round_float_mantissa(values, 52).equals(values)

    empty = polars.Series("x", [], dtype=polars.Float64)
    assert round_float_mantissa(empty, 36).equals(empty)


def test_round_float_mantissa_errors():
    with pytest.raises(ValueError, match="expected a Float64"):
        round_float_mantissa(polars.Series("x", [1, 2]), 36)

    for bits in [0, 53]:
        with pytest.raises(ValueError, match="bits must be"):
            round_float_mantissa(polars.Series("x", [1.0]), bits)


def test_round_confSummary_dataframe():
    _, fibermap = _read_confSummary_raw(TEST_CONFSUMMARY)
    raw = polars.DataFrame(fibermap).select(
        polars.selectors.float() & ~polars.selectors.by_name("mag")
    )

    rounded = round_confSummary_dataframe(raw)

    for column in raw.columns:
        if column in CONFSUMMARY_PARQUET_ROUNDED_COLUMNS:
            assert not rounded[column].equals(raw[column]), column
            bits = CONFSUMMARY_PARQUET_MANTISSA_BITS
            assert (_mantissa_low_bits(rounded[column], bits) == 0).all(), column
            assert numpy.allclose(rounded[column], raw[column], rtol=2.0**-37, atol=0)
        else:
            assert rounded[column].equals(raw[column]), column

    # Missing columns are ignored.
    no_xwok = raw.drop("xwok")
    assert round_confSummary_dataframe(no_xwok).columns == no_xwok.columns


def test_confSummary_to_dataframe_rounded():
    df = _get_test_dataframe()

    for column in CONFSUMMARY_PARQUET_ROUNDED_COLUMNS:
        bits = CONFSUMMARY_PARQUET_MANTISSA_BITS
        assert (_mantissa_low_bits(df[column], bits) == 0).all(), column

    # Columns that are not rounded match the Yanny file exactly.
    _, yanny_fibermap = _read_confSummary_raw(TEST_CONFSUMMARY)
    zwok = set(yanny_fibermap["zwok"].tolist()) - {-999.0}
    assert set(df["zwok"].drop_nulls().to_list()) == zwok


def test_confSummary_to_dataframe_unknown_header():
    df = _get_test_dataframe({"bad_keyword": 1})

    assert "bad_keyword" not in df.columns
    assert df.schema == polars.Schema(CONFSUMMARY_PARQUET_SCHEMA)


def test_confSummary_dataframes_concatenate():
    df = _get_test_dataframe()
    df_F = _get_test_dataframe({"rotator_angle": 10.0, "fvc_rms": 0.01}, "F")

    assert df_F["rotator_angle"].unique().to_list() == [10.0]

    concat = polars.concat([df, df_F])
    assert concat.height == 3000
    assert sorted(concat["flavour"].unique().to_list()) == ["", "F"]


@pytest.mark.parametrize("flavour", ["", "F", "S", "FS"])
def test_confSummary_to_dataframe_flavour(flavour: str):
    df = _get_test_dataframe(flavour=flavour)

    assert df.schema == polars.Schema(CONFSUMMARY_PARQUET_SCHEMA)
    assert df["flavour"].null_count() == 0
    assert df["flavour"].unique().to_list() == [flavour]


def test_get_confSummary_staging_path(staging_dir: pathlib.Path):
    path = get_confSummary_staging_path(10004440, "F")
    assert path == staging_dir / "confSummaryF-10004440.parquet"

    path = get_confSummary_staging_path(12345, staging_dir="/some/dir")
    assert path == pathlib.Path("/some/dir/confSummary-12345.parquet")


def test_get_confSummary_staging_path_not_set(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setitem(jaeger.config["configuration"], "summary_files", {})

    with pytest.raises(JaegerError):
        get_confSummary_staging_path(1)


@pytest.mark.parametrize("use_s3_bucket", [None, True, False])
def test_stage_confSummary_parquet(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    staging_dir: pathlib.Path,
    use_s3_bucket: bool | None,
):
    path = write_confSummary_parquet(_get_test_dataframe(), tmp_path / "test.parquet")

    staged = stage_confSummary_parquet(path, 26, "F", use_s3_bucket=use_s3_bucket)

    if use_s3_bucket is False:
        assert staged is None
        assert not staging_dir.exists()
    else:
        assert staged == staging_dir / "confSummaryF-26.parquet"
        assert list(staging_dir.iterdir()) == [staged]  # No temporary files left.
        assert staged.read_bytes() == path.read_bytes()


def test_stage_confSummary_parquet_disabled(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
):
    # S3 bucket disabled by default.
    monkeypatch.setitem(jaeger.config["configuration"], "summary_files", {})

    path = write_confSummary_parquet(_get_test_dataframe(), tmp_path / "test.parquet")

    assert stage_confSummary_parquet(path, 26) is None


def test_write_confSummary_parquet(tmp_path: pathlib.Path):
    df = _get_test_dataframe()

    path = tmp_path / "staging" / "confSummary-1.parquet"
    write_confSummary_parquet(df, path)

    assert path.exists()
    assert list(path.parent.iterdir()) == [path]  # No temporary files left.

    df_read = polars.read_parquet(path)
    assert df_read.equals(df)

    metadata = pyarrow.parquet.ParquetFile(path).metadata
    assert metadata.row_group(0).column(0).compression == "ZSTD"

    # Overwrite.
    write_confSummary_parquet(df.head(10), path)
    assert polars.read_parquet(path).height == 10


@pytest.mark.parametrize("use_s3_bucket", [True, False])
@pytest.mark.parametrize("write_parquet", [None, True, False])
def test_copy_summary_file_parquet(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    staging_dir: pathlib.Path,
    write_parquet: bool | None,
    use_s3_bucket: bool,
):
    monkeypatch.setenv("SDSSCORE_DIR", str(tmp_path / "sdsscore"))
    monkeypatch.setitem(jaeger.config, "observatory", "APO")
    monkeypatch.setitem(
        jaeger.config["configuration"]["summary_files"],
        "use_s3_bucket",
        use_s3_bucket,
    )

    orig_path = Configuration._get_summary_file_path(1, "APO", "F")
    pathlib.Path(orig_path).parent.mkdir(parents=True)
    shutil.copyfile(TEST_CONFSUMMARY, orig_path)

    copy_summary_file(1, 2, 100, "F", write_parquet=write_parquet)

    new_path = pathlib.Path(Configuration._get_summary_file_path(2, "APO", "F"))
    assert new_path.exists()

    # The Parquet file is written next to the Yanny file in $SDSSCORE_DIR.
    parquet_path = new_path.with_suffix(".parquet")
    staged_path = staging_dir / "confSummaryF-2.parquet"

    if write_parquet is False:
        assert not parquet_path.exists()
        assert not staged_path.exists()
    else:
        assert parquet_path.exists()
        assert staged_path.exists() is use_s3_bucket

        df = polars.read_parquet(parquet_path)
        assert df["configuration_id"].unique().to_list() == [2]
        assert df["design_id"].unique().to_list() == [100]
        assert df["cloned_from"].unique().to_list() == [1]
        assert df["flavour"].unique().to_list() == ["F"]
