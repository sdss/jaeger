#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2021-11-14
# @Filename: test_fvc.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)


from __future__ import annotations

import asyncio
import logging
import pathlib
from collections.abc import Sequence
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from typing import Any, ClassVar

import numpy
import pandas
import polars
import pytest
import pytest_mock
from astropy.io import fits
from astropy.table import Table

from coordio import transforms

import jaeger
from jaeger.exceptions import FVCError, TrajectoryError
from jaeger.fps import FPS
from jaeger.fvc import (
    FVC,
    NoLightInImage,
    get_transform,
    plotFVCResultsMP,
)
from jaeger.ieb import IEB
from jaeger.target import Design
from jaeger.target.schemas import FIBRE_DATA_SCHEMA
from jaeger.testing import MockFPS

from . import check_database, check_fps_calibrations_version


def get_data_from_proc_fimg(path: pathlib.Path):
    """Returns the fibre data from a FVC file and offsets."""

    hdul = fits.open(str(path))

    fd_fits = hdul["FIBERDATA"].data
    fd = polars.DataFrame({col: fd_fits[col].tolist() for col in fd_fits.names})

    schema: dict[Any, Any] = {}
    for col in fd.columns:
        if col in FIBRE_DATA_SCHEMA:
            schema[col] = FIBRE_DATA_SCHEMA[col]
        else:
            schema[col] = fd[col].dtype

    fd = fd.fill_nan(None).cast(schema).sort(["positioner_id", "fibre_type"])

    off_fits = hdul["OFFSETS"].data
    off = polars.DataFrame({col: off_fits[col].tolist() for col in off_fits.names})

    return fd, off.sort("positioner_id")


FVC_PROCESSING_SEP = (
    pathlib.Path(__file__).parent / "data" / "fvc_processing_sep.parquet"
)


@pytest.fixture()
def get_fimg_paths():
    """Returns the paths of the fimg, proc-fimg file and calibration fimg."""

    fcam_dir = pathlib.Path(__file__).parent / "data" / "fcam"

    return (
        fcam_dir / "60428/fimg-fvc1n-0027.fits",
        fcam_dir / "60428/proc-fimg-fvc1n-0027.fits",
        fcam_dir / "calib/medComb.fits",
    )


async def test_fvc():
    fvc = FVC("APO")
    assert fvc.command is None


async def test_get_fibre_data_fcam(get_fimg_paths: Sequence[pathlib.Path]):
    _, proc_fimg_path, _ = get_fimg_paths

    fibre_data, *_ = get_data_from_proc_fimg(proc_fimg_path)
    assert fibre_data.height == 1500
    assert fibre_data["assigned"].dtype == polars.Boolean


async def test_fvc_processing(
    get_fimg_paths: Sequence[pathlib.Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    mock_fps: MockFPS,
    mocker: pytest_mock.MockFixture,
):
    check_fps_calibrations_version()
    check_database()

    fimf_path, proc_fimg_path, calib_fimg_path = get_fimg_paths

    monkeypatch.setitem(jaeger.config["fvc"], "dark_image", calib_fimg_path)

    fvc = FVC("APO")

    fibre_data, offsets = get_data_from_proc_fimg(proc_fimg_path)

    measured = (
        fibre_data.filter(polars.col.fibre_type == "Metrology")
        .select(
            polars.col.positioner_id,
            polars.col.fibre_type,
            polars.selectors.ends_with("_measured"),
        )
        .sort("positioner_id")
    )

    # Nullify the wok measured columns since that's how the FVC would see it.
    fibre_data = fibre_data.with_columns(
        xwok_measured=polars.lit(None, dtype=polars.Float64),
        ywok_measured=polars.lit(None, dtype=polars.Float64),
        zwok_measured=polars.lit(None, dtype=polars.Float64),
        xwok_report_metrology=polars.lit(None, dtype=polars.Float64),
        ywok_report_metrology=polars.lit(None, dtype=polars.Float64),
    )

    # Get the positioner alpha/beta reported as a dict and array.
    positioner_coords = {}
    reported_positions = numpy.zeros((500, 3), dtype=numpy.float64)
    for irow, row in enumerate(offsets.rows(named=True)):
        pid = row["positioner_id"]
        positioner_coords[pid] = (row["alpha_reported"], row["beta_reported"])
        reported_positions[irow, :] = (pid, row["alpha_reported"], row["beta_reported"])

    fvc.process_fvc_image(
        fimf_path,
        positioner_coords,
        fibre_data=fibre_data,
        centroid_method="sep",
        rot_ref_angle=135.4,
        polids=numpy.arange(33).tolist(),
    )

    assert fvc.fitrms is not None and fvc.fitrms > 0.05 and fvc.fitrms < 0.06

    assert fvc.fibre_data is not None

    fvc_met_fdata = (
        fvc.fibre_data.filter(polars.col.fibre_type == "Metrology")
        .select(["positioner_id", "xwok_measured", "ywok_measured"])
        .sort("positioner_id")
    )

    # The reference proc- image was processed with the "nudge" centroid method,
    # which coordio no longer supports. The expected values for "sep" were
    # generated from the same image. As a sanity check, most metrology fibres
    # must also agree with the "nudge" reference.
    expected = polars.read_parquet(FVC_PROCESSING_SEP).sort("positioner_id")
    assert fvc_met_fdata["positioner_id"].to_list() == (
        expected["positioner_id"].to_list()
    )

    for column in ["xwok_measured", "ywok_measured"]:
        numpy.testing.assert_allclose(
            fvc_met_fdata[column].to_numpy(),
            expected[column].to_numpy(),
            atol=1e-5,
        )

    distance = numpy.hypot(
        fvc_met_fdata["xwok_measured"].to_numpy()
        - measured["xwok_measured"].to_numpy(),
        fvc_met_fdata["ywok_measured"].to_numpy()
        - measured["ywok_measured"].to_numpy(),
    )
    assert (distance < 0.2).sum() >= 495

    # Run calculate_offsets()
    fvc.calculate_offsets(reported_positions)

    assert fvc.offsets is not None

    offsets_fvc = fvc.offsets.clone().sort("positioner_id")
    assert offsets_fvc["positioner_id"].to_list() == (
        expected["positioner_id"].to_list()
    )

    for column in ["alpha_offset_corrected", "beta_offset_corrected"]:
        numpy.testing.assert_allclose(
            offsets_fvc[column].to_numpy(),
            expected[column].to_numpy(),
            atol=1e-5,
        )

    # Write confSummaryF
    # We set a configuration because it's needed, but which one should not matter.
    design = Design(21637)
    design.configuration.write_to_database()

    fvc.configuration = design.configuration

    confSummaryF_path = tmp_path / "confSummaryF.par"
    fvc.write_summary_F(str(confSummaryF_path))
    assert confSummaryF_path.exists()

    # Write proc- file.
    # Set a mock FPS with the current FPS positions.
    positioner_coords_dict = {
        positioner_id: {"alpha": alpha_beta_tuple[0], "beta": alpha_beta_tuple[1]}
        for positioner_id, alpha_beta_tuple in positioner_coords.items()
    }
    mock_fps.rearrange(positioner_coords_dict)
    fvc.fps = mock_fps

    proc_gimg_path = tmp_path / "proc_gimg.fits"
    await fvc.write_proc_image(new_filename=str(proc_gimg_path))
    assert proc_gimg_path.exists()

    # Send trajectory
    mocker.patch.object(fvc.fps, "send_trajectory")
    await fvc.apply_correction()


FCAM_DIR = pathlib.Path(__file__).parent / "data" / "fcam"
PROC_FIMG = FCAM_DIR / "60428" / "proc-fimg-fvc1n-0027.fits"


@dataclass
class ReferenceData:
    """Data from the reference processed FVC image."""

    fibre_data: polars.DataFrame
    offsets: polars.DataFrame
    positioner_table_meas: pandas.DataFrame
    fiducial_coords_meas: pandas.DataFrame
    centroids: pandas.DataFrame

    @property
    def reported_positions(self) -> numpy.ndarray:
        return self.offsets.select(
            "positioner_id",
            "alpha_reported",
            "beta_reported",
        ).to_numpy()

    @property
    def reported_dict(self) -> dict[int, tuple[float, float]]:
        return {
            int(row[0]): (float(row[1]), float(row[2]))
            for row in self.reported_positions
        }

    def subset(self, n_positioners: int = 20):
        """Returns the fibre data and reported positions for a few positioners.

        Converting from wok to positioner coordinates is slow, so this is used
        to speed up the tests that do not need the full array.

        """

        pids = self.offsets["positioner_id"].sort()[:n_positioners]

        fibre_data = self.fibre_data.filter(
            polars.col.positioner_id.is_in(pids.implode())
        )
        reported = self.reported_positions
        reported = reported[numpy.isin(reported[:, 0], pids.to_numpy())]

        return fibre_data, reported

    def unmeasured_fibre_data(self) -> polars.DataFrame:
        """Returns the fibre data with the measured columns nullified."""

        null = polars.lit(None, dtype=polars.Float64)

        return self.fibre_data.with_columns(
            xwok_measured=null,
            ywok_measured=null,
            zwok_measured=null,
            xwok_report_metrology=null,
            ywok_report_metrology=null,
        )


def _read_table(hdul: fits.HDUList, name: str, add_index: bool = False):
    df = Table.read(hdul[name]).to_pandas()
    if add_index:
        df.insert(0, "index", numpy.arange(len(df)))
    return df


@pytest.fixture(scope="module")
def reference():
    """Loads the data from the reference processed image."""

    fibre_data, offsets = get_data_from_proc_fimg(PROC_FIMG)

    with fits.open(PROC_FIMG) as hdul:
        return ReferenceData(
            fibre_data=fibre_data,
            offsets=offsets,
            positioner_table_meas=_read_table(hdul, "POSITIONERTABLEMEAS", True),
            fiducial_coords_meas=_read_table(hdul, "FIDUCIALCOORDSMEAS", True),
            centroids=_read_table(hdul, "CENTROIDS"),
        )


def make_fake_transform(
    reference: ReferenceData,
    extract_error: Exception | None = None,
    fit_error: Exception | None = None,
    metadata_error: Exception | None = None,
):
    """Creates a fake ``FVCTransformAPO`` class that returns the reference data."""

    class FakeFVCTransformAPO:
        instances: ClassVar[list[FakeFVCTransformAPO]] = []

        def __init__(self, image_data, positioner_df, rotpos, **kwargs):
            self.image_data = image_data
            self.positioner_df = positioner_df
            self.rotpos = rotpos
            self.kwargs = kwargs

            self.positionerTableMeas = None
            self.fiducialCoordsMeas = None
            self.centType = None
            self.newInvKin = None

            self.instances.append(self)

        def extractCentroids(self):
            if extract_error:
                raise extract_error
            return reference.centroids.copy()

        def fit(self, centType=None, newInvKin=True):
            if fit_error:
                raise fit_error

            self.centType = centType
            self.newInvKin = newInvKin
            self.positionerTableMeas = reference.positioner_table_meas.copy()
            self.fiducialCoordsMeas = reference.fiducial_coords_meas.copy()

        def getMetadata(self):
            if metadata_error:
                raise metadata_error
            return [("FVC_TEST", 1.5, "Test keyword")]

    return FakeFVCTransformAPO


@pytest.fixture()
def patch_transform(mocker: pytest_mock.MockerFixture, reference: ReferenceData):
    """Returns a function that patches ``get_transform`` with a fake transform."""

    def _patch(**kwargs):
        fake = make_fake_transform(reference, **kwargs)
        mocker.patch("jaeger.fvc.get_transform", return_value=fake)
        return fake

    yield _patch


@pytest.fixture()
def fvc(
    mock_fps: MockFPS,
    mocker: pytest_mock.MockerFixture,
    monkeypatch: pytest.MonkeyPatch,
):
    """An FVC instance using the mock FPS."""

    mock_fps._configuration = None
    mocker.patch.object(FPS, "get_instance", return_value=mock_fps)

    monkeypatch.setitem(jaeger.config["fvc"], "dark_image", False)
    monkeypatch.setitem(jaeger.config["fvc"], "polids", None)

    # process_fvc_image() may replace plotFVCResults. Make sure it is restored.
    monkeypatch.setattr(transforms, "plotFVCResults", transforms.plotFVCResults)

    yield FVC("APO")


@pytest.fixture()
def raw_image(tmp_path: pathlib.Path):
    """Writes a small synthetic raw FVC image."""

    data = numpy.arange(20 * 30, dtype=numpy.uint16).reshape(20, 30)

    header = fits.Header()
    header["IPA"] = 135.4

    path = tmp_path / "fimg-fvc1n-0001.fits"
    fits.HDUList([fits.PrimaryHDU(), fits.ImageHDU(data, header=header)]).writeto(path)

    return path


@pytest.fixture()
def processed_fvc(
    fvc: FVC,
    raw_image: pathlib.Path,
    reference: ReferenceData,
    patch_transform,
):
    """An FVC instance that has processed the raw image with the fake transform."""

    patch_transform()

    fvc.process_fvc_image(
        raw_image,
        reference.reported_dict,
        fibre_data=reference.unmeasured_fibre_data(),
        centroid_method="sep",
    )

    yield fvc


def test_get_transform():
    assert get_transform("apo").__name__ == "FVCTransformAPO"
    assert get_transform("LCO").__name__ == "FVCTransformLCO"

    with pytest.raises(ValueError):
        get_transform("XYZ")


async def test_plot_fvc_results_mp(mocker: pytest_mock.MockerFixture):
    plot_mock = mocker.patch.object(transforms, "plotFVCResults")

    plotFVCResultsMP(asyncio.get_running_loop(), 1, a=2)
    await asyncio.sleep(0)

    plot_mock.assert_called_once_with(1, a=2)


def test_set_command(fvc: FVC):
    command = MagicMock()
    command.status.is_done = False

    fvc.set_command(command)
    assert fvc.command is command

    done_command = MagicMock()
    done_command.status.is_done = True

    with pytest.raises(FVCError, match="Command is done"):
        fvc.set_command(done_command)


@pytest.mark.parametrize(
    "level,method",
    [
        (logging.DEBUG, "debug"),
        (logging.INFO, "info"),
        (logging.WARNING, "warning"),
        (logging.ERROR, "error"),
    ],
)
def test_log_to_command(fvc: FVC, level: int, method: str):
    fvc.command = MagicMock()

    fvc.log("test message", level=level, broadcast=True)

    getattr(fvc.command, method).assert_called_once_with(
        "[FVC]: test message",
        broadcast=True,
    )


def test_log_no_command_output(fvc: FVC):
    fvc.command = MagicMock()

    fvc.log("test message", to_command=False)

    fvc.command.info.assert_not_called()


def test_process_fvc_image(
    fvc: FVC,
    raw_image: pathlib.Path,
    reference: ReferenceData,
    patch_transform,
):
    fake = patch_transform()

    proc_hdu, fibre_data, centroids = fvc.process_fvc_image(
        raw_image,
        reference.reported_dict,
        fibre_data=reference.unmeasured_fibre_data(),
        centroid_method="sep",
        polids=[0, 1, 2],
        rot_ref_angle=120.0,
        use_new_invkin=False,
    )

    assert len(fake.instances) == 1
    transform = fake.instances[0]

    assert transform.rotpos == pytest.approx(135.4)
    assert transform.kwargs["polids"] == [0, 1, 2]
    assert transform.kwargs["telRotAngRef"] == 120.0
    assert transform.kwargs["plotPathPrefix"] is None
    assert transform.centType == "sep"
    assert transform.newInvKin is False

    # The positioner table passed to the transform has the reported positions.
    assert len(transform.positioner_df) == 500
    assert list(transform.positioner_df.columns) == [
        "positionerID",
        "alphaReport",
        "betaReport",
    ]

    # Columns are flipped at APO.
    raw_data = fits.getdata(raw_image, 1)
    numpy.testing.assert_array_equal(transform.image_data, raw_data[:, ::-1])

    assert fvc.centroid_method == "sep"
    assert fvc.fvc_transform is transform
    assert fvc.image_path == str(raw_image)
    assert fvc.raw_hdu is not None
    assert centroids is not None and centroids.height == len(reference.centroids)

    # The measured wok coordinates are populated from positionerTableMeas.
    def _metrology(df: polars.DataFrame):
        return df.filter(polars.col.fibre_type == "Metrology").sort("positioner_id")

    numpy.testing.assert_allclose(
        _metrology(fibre_data)["xwok_measured"].to_numpy(),
        _metrology(reference.fibre_data)["xwok_measured"].to_numpy(),
    )

    # Positioners with wokErrWarn are flagged as dubious.
    dubious_ptm = reference.positioner_table_meas.query("wokErrWarn").positionerID
    dubious = fibre_data.filter(polars.col.dubious)["positioner_id"].unique()
    assert set(dubious.to_list()) == set(dubious_ptm.tolist())

    # Same RMS as the original processing.
    assert 0.05 < fvc.fitrms < 0.06
    assert fvc.perc_90 > 0
    assert 0 <= fvc.fvc_percent_reached <= 100

    assert proc_hdu.header["FITRMS"] == pytest.approx(fvc.fitrms * 1000)
    assert proc_hdu.header["FVCITER"] == 1
    assert proc_hdu.header["DARKFILE"] == "False"


def test_process_fvc_image_reports_centroid_method(
    fvc: FVC,
    raw_image: pathlib.Path,
    reference: ReferenceData,
    patch_transform,
):
    patch_transform()

    fvc.command = MagicMock()

    fvc.process_fvc_image(
        raw_image,
        reference.reported_dict,
        fibre_data=reference.unmeasured_fibre_data(),
        centroid_method="winpos",
    )

    fvc.command.info.assert_any_call(fvc_centroid_method="winpos")

    # A warning is issued for the dubious positioners.
    warnings = [call.args[0] for call in fvc.command.warning.call_args_list]
    assert any("dubious centroid matches" in warning for warning in warnings)


def test_process_fvc_image_no_assigned(
    fvc: FVC,
    raw_image: pathlib.Path,
    reference: ReferenceData,
    patch_transform,
    mocker: pytest_mock.MockerFixture,
):
    patch_transform()

    # Remove dubious matches and offline robots.
    ptm = reference.positioner_table_meas.copy()
    ptm["wokErrWarn"] = False
    mocker.patch.object(reference, "positioner_table_meas", ptm)

    fibre_data = reference.unmeasured_fibre_data().with_columns(
        assigned=False,
        offline=False,
        disabled=False,
        valid=True,
    )

    fvc.process_fvc_image(raw_image, reference.reported_dict, fibre_data=fibre_data)

    # All matched fibres are used, which yields a finite RMS.
    assert fvc.fitrms > 0 and numpy.isfinite(fvc.fitrms)


@pytest.mark.xfail(
    reason="When no fibres are assigned, process_fvc_image() (fvc.py:497) filters "
    "with offline/disabled/dubious/valid .all() aggregated over the whole frame "
    "instead of .over('positioner_id'), so a single offline or dubious robot "
    "removes all fibres and numpy.percentile() fails on an empty array.",
    strict=True,
)
def test_process_fvc_image_no_assigned_with_offline(
    fvc: FVC,
    raw_image: pathlib.Path,
    reference: ReferenceData,
    patch_transform,
):
    patch_transform()

    # The reference data has offline robots and dubious matches.
    fibre_data = reference.unmeasured_fibre_data().with_columns(assigned=False)

    fvc.process_fvc_image(raw_image, reference.reported_dict, fibre_data=fibre_data)

    # The RMS is calculated from the matched fibres of the non-offline robots.
    assert fvc.fitrms > 0 and numpy.isfinite(fvc.fitrms)


def test_process_fvc_image_from_configuration(
    fvc: FVC,
    raw_image: pathlib.Path,
    reference: ReferenceData,
    patch_transform,
):
    patch_transform()

    configuration = MagicMock()
    configuration.fibre_data = reference.unmeasured_fibre_data()

    fvc.process_fvc_image(
        raw_image,
        reference.reported_dict,
        configuration=configuration,
    )

    assert fvc.configuration is configuration
    assert fvc.fibre_data is not None and fvc.fibre_data.height == 1500


@pytest.mark.parametrize("plot", [True, "plots"])
def test_process_fvc_image_plot_path(
    fvc: FVC,
    raw_image: pathlib.Path,
    reference: ReferenceData,
    patch_transform,
    plot: bool | str,
    tmp_path: pathlib.Path,
):
    fake = patch_transform()

    plot_dir = str(tmp_path / "plots")
    plot_arg = True if plot is True else plot_dir

    fvc.process_fvc_image(
        raw_image,
        reference.reported_dict,
        fibre_data=reference.unmeasured_fibre_data(),
        plot=plot_arg,
    )

    plot_path_prefix = fake.instances[0].kwargs["plotPathPrefix"]

    if plot is True:
        assert plot_path_prefix == str(tmp_path / "proc-fimg-fvc1n-0001")
    else:
        assert plot_path_prefix == plot_dir + "/proc-fimg-fvc1n-0001"


async def test_process_fvc_image_with_loop(
    fvc: FVC,
    raw_image: pathlib.Path,
    reference: ReferenceData,
    patch_transform,
):
    patch_transform()

    original = transforms.plotFVCResults

    fvc.process_fvc_image(
        raw_image,
        reference.reported_dict,
        fibre_data=reference.unmeasured_fibre_data(),
        loop=asyncio.get_running_loop(),
    )

    # plotFVCResults is replaced with a function that creates a task.
    assert transforms.plotFVCResults is not original
    assert transforms.plotFVCResults.func is plotFVCResultsMP


def test_process_fvc_image_dark(
    fvc: FVC,
    raw_image: pathlib.Path,
    reference: ReferenceData,
    patch_transform,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
):
    fake = patch_transform()

    dark_path = tmp_path / "dark.fits"
    fits.PrimaryHDU(numpy.ones((20, 30), dtype=numpy.float32) * 10).writeto(dark_path)

    monkeypatch.setitem(jaeger.config["fvc"], "dark_image", str(dark_path))

    proc_hdu, *_ = fvc.process_fvc_image(
        raw_image,
        reference.reported_dict,
        fibre_data=reference.unmeasured_fibre_data(),
    )

    raw_data = fits.getdata(raw_image, 1).astype(numpy.float32)
    expected = (raw_data - 10)[:, ::-1]

    numpy.testing.assert_allclose(fake.instances[0].image_data, expected)
    assert proc_hdu.header["DARKFILE"] == str(dark_path)


def test_process_fvc_image_dark_missing(
    fvc: FVC,
    raw_image: pathlib.Path,
    reference: ReferenceData,
    patch_transform,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
):
    fake = patch_transform()

    monkeypatch.setitem(jaeger.config["fvc"], "dark_image", str(tmp_path / "no.fits"))

    fvc.command = MagicMock()
    fvc.process_fvc_image(
        raw_image,
        reference.reported_dict,
        fibre_data=reference.unmeasured_fibre_data(),
    )

    # No dark correction applied.
    raw_data = fits.getdata(raw_image, 1)
    numpy.testing.assert_allclose(fake.instances[0].image_data, raw_data[:, ::-1])

    warnings = [call.args[0] for call in fvc.command.warning.call_args_list]
    assert any("Dark frame" in warning for warning in warnings)


def test_process_fvc_image_lco_no_flip(
    fvc: FVC,
    raw_image: pathlib.Path,
    reference: ReferenceData,
    patch_transform,
    monkeypatch: pytest.MonkeyPatch,
):
    fake = patch_transform()

    monkeypatch.setattr(fvc.fps, "observatory", "LCO")

    fvc.process_fvc_image(
        raw_image,
        reference.reported_dict,
        fibre_data=reference.unmeasured_fibre_data(),
    )

    raw_data = fits.getdata(raw_image, 1)
    numpy.testing.assert_allclose(fake.instances[0].image_data, raw_data)


def test_process_fvc_image_missing_file(fvc: FVC, tmp_path: pathlib.Path):
    with pytest.raises(FVCError, match="does not exist"):
        fvc.process_fvc_image(tmp_path / "missing.fits", {})


def test_process_fvc_image_no_fibre_data(fvc: FVC, raw_image: pathlib.Path):
    with pytest.raises(FVCError, match="No fibre data"):
        fvc.process_fvc_image(raw_image, {})


def test_process_fvc_image_no_ipa(
    fvc: FVC,
    reference: ReferenceData,
    tmp_path: pathlib.Path,
    patch_transform,
):
    patch_transform()

    header = fits.Header()
    header["IPA"] = None

    path = tmp_path / "fimg-fvc1n-0002.fits"
    image = fits.ImageHDU(numpy.zeros((5, 5)), header=header)
    fits.HDUList([fits.PrimaryHDU(), image]).writeto(path)

    with pytest.raises(FVCError, match="IPA keyword"):
        fvc.process_fvc_image(
            path,
            reference.reported_dict,
            fibre_data=reference.unmeasured_fibre_data(),
        )


@pytest.mark.parametrize(
    "transform_kwargs,error",
    [
        (
            {"extract_error": RuntimeError("Too few centroids found in image")},
            NoLightInImage,
        ),
        ({"extract_error": RuntimeError("Something else")}, RuntimeError),
        ({"fit_error": ValueError("zero-size array to reduction")}, NoLightInImage),
        ({"fit_error": ValueError("SVD did not converge")}, NoLightInImage),
        ({"fit_error": ValueError("Another error")}, ValueError),
    ],
)
def test_process_fvc_image_errors(
    fvc: FVC,
    raw_image: pathlib.Path,
    reference: ReferenceData,
    patch_transform,
    transform_kwargs: dict[str, Any],
    error: type[Exception],
):
    patch_transform(**transform_kwargs)

    with pytest.raises(error):
        fvc.process_fvc_image(
            raw_image,
            reference.reported_dict,
            fibre_data=reference.unmeasured_fibre_data(),
        )

    if error is not NoLightInImage or "fit_error" in transform_kwargs:
        # fibre_data is set even if the transform fails.
        assert fvc.fibre_data is not None


async def test_update_ieb_info(fvc: FVC, mocker: pytest_mock.MockerFixture):
    ieb = mocker.MagicMock(spec=IEB)

    device = mocker.MagicMock()
    device.read = AsyncMock(return_value=(12.5, "degC"))
    ieb.get_device.return_value = device

    fvc.fps.ieb = ieb

    await fvc.update_ieb_info()

    assert set(fvc.ieb_data) == set(jaeger.config["fvc"]["ieb_keys"])
    assert all(value == 12.5 for value in fvc.ieb_data.values())


async def test_update_ieb_info_fails(fvc: FVC, mocker: pytest_mock.MockerFixture):
    ieb = mocker.MagicMock(spec=IEB)
    ieb.get_device.side_effect = ValueError("device not found")

    fvc.fps.ieb = ieb
    fvc.command = MagicMock()

    await fvc.update_ieb_info()

    assert all(value == -999.0 for value in fvc.ieb_data.values())
    fvc.command.warning.assert_called_once()


async def test_update_ieb_info_no_ieb(fvc: FVC):
    fvc.fps.ieb = None

    await fvc.update_ieb_info()

    assert all(value == -999.0 for value in fvc.ieb_data.values())


def test_calculate_offsets(fvc: FVC, reference: ReferenceData):
    fvc.fibre_data = reference.fibre_data

    offsets = fvc.calculate_offsets(reference.reported_positions)

    assert fvc.offsets is offsets
    assert fvc.k == jaeger.config["fvc"]["k"]

    offsets = offsets.sort("positioner_id")
    expected = reference.offsets.sort("positioner_id")

    assert offsets["transformation_valid"].to_list() == (
        expected["transformation_valid"].cast(polars.Boolean).to_list()
    )

    for column in [
        "alpha_offset_corrected",
        "beta_offset_corrected",
        "alpha_new",
        "beta_new",
        "xwok_distance",
        "ywok_distance",
    ]:
        numpy.testing.assert_allclose(
            offsets[column].to_numpy(),
            expected[column].to_numpy(),
            atol=1e-5,
            err_msg=column,
        )


def test_calculate_offsets_k_and_clipping(fvc: FVC, reference: ReferenceData):
    fibre_data, reported = reference.subset()

    offsets = fvc.calculate_offsets(
        reported,
        fibre_data=fibre_data,
        k=0.5,
        max_correction=0.01,
    )

    assert fvc.k == 0.5

    valid = offsets.filter(polars.col.transformation_valid)

    alpha_offset = valid["alpha_offset"].to_numpy()
    alpha_offset_c = valid["alpha_offset_corrected"].to_numpy()

    # Corrected offsets are the clipped proportional offsets.
    expected = numpy.clip(0.5 * alpha_offset, -0.01, 0.01)
    numpy.testing.assert_allclose(alpha_offset_c, expected, atol=1e-10)

    numpy.testing.assert_allclose(
        valid["alpha_new"].to_numpy(),
        valid["alpha_reported"].to_numpy() + alpha_offset_c,
    )


def test_calculate_offsets_no_fibre_data(fvc: FVC, reference: ReferenceData):
    with pytest.raises(FVCError, match="No fibre data"):
        fvc.calculate_offsets(reference.reported_positions)


def test_calculate_offsets_not_measured(fvc: FVC, reference: ReferenceData):
    fibre_data = reference.fibre_data.with_columns(
        xwok_measured=polars.when(polars.col.positioner_id == 3)
        .then(-999.0)
        .otherwise(polars.col.xwok_measured)
    )

    with pytest.raises(FVCError, match="not been measured"):
        fvc.calculate_offsets(reference.reported_positions, fibre_data=fibre_data)


def test_calculate_offsets_no_expected_alpha_beta(fvc: FVC, reference: ReferenceData):
    fvc.command = MagicMock()

    fibre_data, reported = reference.subset()
    fibre_data = fibre_data.drop("alpha", "beta")

    # Expected positions are taken from the reported positions.
    offsets = fvc.calculate_offsets(reported, fibre_data)

    numpy.testing.assert_allclose(
        offsets["alpha_expected"].to_numpy(),
        offsets["alpha_reported"].to_numpy(),
    )

    fvc.command.warning.assert_called()


def test_calculate_offsets_out_of_range(fvc: FVC, reference: ReferenceData):
    """Tests clipping of new positions and handling of left-handed robots."""

    fibre_data, reported = reference.subset()

    met = fibre_data.filter(polars.col.fibre_type == "Metrology")
    met = met.filter(polars.col.alpha.is_not_null()).sort("positioner_id")
    pid_alpha, pid_beta, pid_lh = met["positioner_id"][0:3].to_list()

    # Set the reported positions so that the new positions are out of range.
    reported[reported[:, 0] == pid_alpha, 1] = 359.99
    reported[reported[:, 0] == pid_beta, 2] = 179.99

    # A robot with expected beta >= 180 cannot be converted.
    fibre_data = fibre_data.with_columns(
        beta=polars.when(polars.col.positioner_id == pid_lh)
        .then(185.0)
        .otherwise(polars.col.beta)
    )

    offsets = fvc.calculate_offsets(
        reported,
        fibre_data=fibre_data,
        max_correction=360,
    )

    assert offsets["alpha_new"].min() >= 0  # type: ignore
    assert offsets["alpha_new"].max() <= 360  # type: ignore
    assert offsets["beta_new"].min() >= 0  # type: ignore
    assert offsets["beta_new"].max() <= 180  # type: ignore

    row_lh = offsets.filter(polars.col.positioner_id == pid_lh).row(0, named=True)
    assert row_lh["transformation_valid"] is False
    assert numpy.isnan(row_lh["alpha_offset_corrected"])

    # The left-handed robot is not moved.
    reported_lh = reported[reported[:, 0] == pid_lh][0]
    assert row_lh["alpha_new"] == reported_lh[1]
    assert row_lh["beta_new"] == reported_lh[2]


async def test_write_proc_image_no_image(fvc: FVC):
    with pytest.raises(FVCError, match="No current image"):
        await fvc.write_proc_image()


async def test_write_proc_image_no_fibre_data(processed_fvc: FVC):
    processed_fvc.fibre_data = None

    with pytest.raises(FVCError, match="Need to run process_fvc_image"):
        await processed_fvc.write_proc_image()


async def test_write_proc_image(
    processed_fvc: FVC,
    reference: ReferenceData,
    raw_image: pathlib.Path,
):
    fvc = processed_fvc

    fvc.offsets = reference.offsets
    fvc.ieb_data = {"TEMPT3": 15.0}

    # Default path is proc- prefixed to the raw image.
    await fvc.write_proc_image()

    proc_path = raw_image.with_name("proc-" + raw_image.name)
    assert proc_path.exists()
    assert fvc.proc_image_path == str(proc_path)

    with fits.open(proc_path) as hdul:
        names = [hdu.name for hdu in hdul]
        for name in [
            "POSITIONERTABLE",
            "WOKCOORDS",
            "FIDUCIALCOORDS",
            "POSITIONERTABLEMEAS",
            "FIDUCIALCOORDSMEAS",
            "FIBERDATA",
            "POSANGLES",
            "CENTROIDS",
            "OFFSETS",
        ]:
            assert name in names

        header = hdul[1].header
        assert header["CONFIGID"] == -999.0
        assert header["CAPPLIED"] is False
        assert header["TEMPT3"] == 15.0
        assert header["FVC_TEST"] == 1.5

        assert len(hdul["OFFSETS"].data) == 500
        assert len(hdul["FIBERDATA"].data) == 1500

        posangles = hdul["POSANGLES"].data
        assert len(posangles) == len(fvc.fps)
        assert numpy.isnan(posangles["cmdAlpha"]).all()


async def test_write_proc_image_with_configuration_no_paths(
    processed_fvc: FVC,
    tmp_path: pathlib.Path,
):
    fvc = processed_fvc

    # A fake configuration with a robot grid without paths.
    robot_dict = {pid: SimpleNamespace(alphaPath=[], betaPath=[]) for pid in fvc.fps}
    fvc.configuration = MagicMock(
        configuration_id=1234,
        robot_grid=SimpleNamespace(robotDict=robot_dict),
    )

    new_filename = tmp_path / "proc-test.fits"
    await fvc.write_proc_image(new_filename)

    with fits.open(new_filename) as hdul:
        assert hdul[1].header["CONFIGID"] == 1234
        assert numpy.isnan(hdul["POSANGLES"].data["cmdAlpha"]).all()


@pytest.mark.xfail(
    reason="write_proc_image() (fvc.py:918-923) uses polars.lit(<list>, "
    "dtype=Float64) to add the cmdAlpha/cmdBeta/startAlpha/startBeta columns. "
    "With the current polars this creates a list literal and raises TypeError, "
    "so the proc- image cannot be written when the configuration robot grid has "
    "paths (the normal case after loading a configuration).",
    strict=True,
)
async def test_write_proc_image_with_configuration(
    processed_fvc: FVC,
    tmp_path: pathlib.Path,
):
    fvc = processed_fvc

    fvc.offsets = None
    fvc.centroids = None
    fvc.correction_applied = True

    # A fake configuration with a robot grid with paths.
    robot_dict = {
        pid: SimpleNamespace(
            alphaPath=[(0, 10.0), (1, 20.0)],
            betaPath=[(0, 170.0), (1, 180.0)],
        )
        for pid in fvc.fps
    }
    fvc.configuration = MagicMock(
        configuration_id=1234,
        robot_grid=SimpleNamespace(robotDict=robot_dict),
    )

    new_filename = tmp_path / "proc-test.fits"
    await fvc.write_proc_image(new_filename)

    with fits.open(new_filename) as hdul:
        header = hdul[1].header
        assert header["CONFIGID"] == 1234
        assert header["CAPPLIED"] is True

        posangles = hdul["POSANGLES"].data
        numpy.testing.assert_allclose(posangles["cmdAlpha"], 10.0)
        numpy.testing.assert_allclose(posangles["cmdBeta"], 170.0)
        numpy.testing.assert_allclose(posangles["startAlpha"], 20.0)
        numpy.testing.assert_allclose(posangles["startBeta"], 180.0)

        assert len(hdul["OFFSETS"].data or []) == 0
        assert len(hdul["CENTROIDS"].data or []) == 0


async def test_write_proc_image_metadata_fails(
    fvc: FVC,
    raw_image: pathlib.Path,
    reference: ReferenceData,
    patch_transform,
    tmp_path: pathlib.Path,
):
    patch_transform(metadata_error=RuntimeError("no metadata"))

    fvc.process_fvc_image(
        raw_image,
        reference.reported_dict,
        fibre_data=reference.unmeasured_fibre_data(),
    )

    fvc.command = MagicMock()
    await fvc.write_proc_image(tmp_path / "proc-test.fits")

    warnings = [call.args[0] for call in fvc.command.warning.call_args_list]
    assert any("Cannot get FVCTransform metadata" in warning for warning in warnings)


@pytest.fixture()
def fvc_offsets(fvc: FVC, reference: ReferenceData):
    """An FVC instance with offsets calculated from the reference data.

    The positioners in the mock FPS are placed at the reported positions.

    """

    positions = {
        pid: {"alpha": alpha, "beta": beta}
        for pid, (alpha, beta) in reference.reported_dict.items()
    }
    fvc.fps.rearrange(positions)  # type: ignore

    # The offsets in the reference file are the same that calculate_offsets()
    # returns (see test_calculate_offsets). Use them to speed up the tests.
    fvc.fibre_data = reference.fibre_data
    fvc.offsets = reference.offsets.with_columns(
        polars.col.transformation_valid.cast(polars.Boolean)
    )

    yield fvc


@pytest.fixture()
def mock_path_pair(mocker: pytest_mock.MockerFixture):
    """Mocks the path generation in apply_correction."""

    yield mocker.patch(
        "jaeger.fvc.get_path_pair_in_executor",
        return_value=({"trajectory": True}, None, False, []),
    )


async def test_apply_correction(
    fvc_offsets: FVC,
    mock_path_pair: MagicMock,
    mocker: pytest_mock.MockerFixture,
):
    fvc = fvc_offsets
    assert fvc.offsets is not None

    send_trajectory = mocker.patch.object(fvc.fps, "send_trajectory")

    await fvc.apply_correction()

    send_trajectory.assert_called_once_with({"trajectory": True}, command=None)
    assert fvc.correction_applied is True

    # Check the robot grid passed to the path generation.
    grid = mock_path_pair.call_args.args[0]

    target_distance = jaeger.config["fvc"]["target_distance"]

    for row in fvc.offsets.iter_rows(named=True):
        robot = grid.robotDict[row["positioner_id"]]
        distance = numpy.hypot(row["xwok_distance"], row["ywok_distance"]) * 1000

        if not row["transformation_valid"]:
            # Not moved.
            assert robot.alpha == pytest.approx(row["alpha_reported"])
        elif distance <= target_distance:
            # Robots that have reached the target are not moved.
            assert robot.isOffline
        elif robot.id not in grid.getCollidedRobotList():
            assert robot.destinationAlpha == pytest.approx(row["alpha_new"])
            assert robot.destinationBeta == pytest.approx(row["beta_new"])


async def test_apply_correction_passed_offsets(
    fvc_offsets: FVC,
    mock_path_pair: MagicMock,
    mocker: pytest_mock.MockerFixture,
):
    fvc = fvc_offsets

    offsets = fvc.offsets
    fvc.offsets = None

    mocker.patch.object(fvc.fps, "send_trajectory")

    await fvc.apply_correction(offsets)
    assert fvc.correction_applied is True


async def test_apply_correction_deadlocks(
    fvc_offsets: FVC,
    mock_path_pair: MagicMock,
    mocker: pytest_mock.MockerFixture,
):
    fvc = fvc_offsets

    mock_path_pair.return_value = ({}, None, True, [1, 2])
    warning = mocker.patch.object(jaeger.log, "warning")
    mocker.patch.object(fvc.fps, "send_trajectory")

    await fvc.apply_correction()

    # The correction is applied anyway.
    assert fvc.correction_applied is True
    assert "Found 2 deadlocks" in warning.call_args.args[0]


async def test_apply_correction_trajectory_fails(
    fvc_offsets: FVC,
    mock_path_pair: MagicMock,
    mocker: pytest_mock.MockerFixture,
):
    fvc = fvc_offsets

    mocker.patch.object(
        fvc.fps,
        "send_trajectory",
        side_effect=TrajectoryError("trajectory failed"),
    )

    with pytest.raises(FVCError, match="Failed executing the correction"):
        await fvc.apply_correction()

    assert fvc.correction_applied is False


async def test_apply_correction_invalid_offsets(
    fvc_offsets: FVC,
    mock_path_pair: MagicMock,
):
    fvc = fvc_offsets
    assert fvc.offsets is not None

    fvc.offsets = fvc.offsets.filter(polars.col.positioner_id != 3)

    with pytest.raises(ValueError, match="Invalid offset data for positioner 3"):
        await fvc.apply_correction()


async def test_apply_correction_locked(fvc: FVC):
    fvc.fps._locked = True

    with pytest.raises(FVCError, match="locked"):
        await fvc.apply_correction()


async def test_apply_correction_no_offsets(fvc: FVC):
    with pytest.raises(FVCError, match="Offsets not set"):
        await fvc.apply_correction()


def test_write_summary_F_no_configuration(processed_fvc: FVC):
    with pytest.raises(FVCError, match="only be called with a configuration"):
        processed_fvc.write_summary_F()


def test_write_summary_F_no_fibre_data(fvc: FVC):
    fvc.configuration = MagicMock()

    with pytest.raises(FVCError, match="No fibre data"):
        fvc.write_summary_F()


def test_write_summary_F(
    processed_fvc: FVC,
    mock_fps: MockFPS,
    tmp_path: pathlib.Path,
    mocker: pytest_mock.MockerFixture,
):
    check_database()

    fvc = processed_fvc

    configuration = Design(21637, fps=mock_fps).configuration
    configuration.configuration_id = 1234

    fvc.configuration = configuration
    fvc.proc_image_path = str(tmp_path / "proc-fimg-fvc1n-0001.fits")
    fvc.ieb_data = {"TEMPT3": 12.3}

    plot_fvc_distances = mocker.patch("jaeger.fvc.plot_fvc_distances")

    path = tmp_path / "confSummaryF-1234.par"
    fvc.write_summary_F(path, extra_headers={"MJD": 60428})

    assert path.exists()

    content = path.read_text()
    assert "fvc_centroid_method sep" in content
    assert "temperature 12.3" in content
    assert "MJD 60428" in content
    assert "proc-fimg-fvc1n-0001.fits" in content

    plot_fvc_distances.assert_called_once()
    assert plot_fvc_distances.call_args.kwargs["path"] == str(
        tmp_path / "proc-fimg-fvc1n-0001_distances.pdf"
    )

    # The original configuration is not modified.
    assert configuration.fibre_data["xwok_measured"].is_null().all()


def test_write_summary_F_no_boresight(
    processed_fvc: FVC,
    tmp_path: pathlib.Path,
    mocker: pytest_mock.MockerFixture,
):
    fvc = processed_fvc
    fvc.command = MagicMock()

    configuration = MagicMock()
    configuration.assignment.boresight = None
    fvc.configuration = configuration

    fvc.proc_image_path = str(tmp_path / "proc-fimg-fvc1n-0001.fits")

    plot_fvc_distances = mocker.patch("jaeger.fvc.plot_fvc_distances")

    fvc.write_summary_F(tmp_path / "confSummaryF.par")

    configuration_copy = configuration.copy.return_value

    # The configuration copy is updated with the measured positions.
    update_coords = configuration_copy.assignment.update_positioner_coordinates
    update_coords.assert_called_once()

    new_positions = update_coords.call_args.args[0]
    assert len(new_positions) > 400

    write_summary = configuration_copy.write_summary
    write_summary.assert_called_once()

    headers = write_summary.call_args.kwargs["headers"]
    assert headers["rotator_angle"] == 135.4
    assert headers["temperature"] == -999.0
    assert headers["fvc_rms"] == fvc.fitrms

    plot_fvc_distances.assert_not_called()

    warnings = [call.args[0] for call in fvc.command.warning.call_args_list]
    assert any("does not have boresight" in warning for warning in warnings)
