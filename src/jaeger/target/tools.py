#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2021-11-10
# @Filename: tools.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import os
import pathlib
import re
import shutil
from collections.abc import Mapping
from functools import cache

from typing import TYPE_CHECKING, Any

import numpy
import polars
import polars.selectors
from astropy.table import Table

from coordio.defaults import calibration
from sdsstools import yanny
from sdsstools.time import get_sjd

import jaeger.target
from jaeger import config, log
from jaeger.exceptions import JaegerError
from jaeger.kaiju import (
    decollide_in_executor,
    get_path_pair_in_executor,
    get_robot_grid,
    get_trajectory_speed,
)
from jaeger.target.schemas import (
    CONFSUMMARY_FIBER_MAP_SCHEMA,
    CONFSUMMARY_HEADER_SCHEMA,
    CONFSUMMARY_PARQUET_COMPRESSION_LEVEL,
    CONFSUMMARY_PARQUET_MANTISSA_BITS,
    CONFSUMMARY_PARQUET_NULL_VALUES,
    CONFSUMMARY_PARQUET_ROUNDED_COLUMNS,
    CONFSUMMARY_PARQUET_SCHEMA,
)
from jaeger.utils.database import connect_database, targetdb


if TYPE_CHECKING:
    from jaeger import FPS
    from jaeger.target.configuration import BaseConfiguration


__all__ = [
    "confSummary_to_dataframe",
    "confSummary_to_dict",
    "configuration_to_dataframe",
    "copy_summary_file",
    "get_confSummaryS_path",
    "get_confSummary_staging_path",
    "get_fibermap_table",
    "get_summary_files_config",
    "get_wok_data",
    "link_confSummaryS",
    "read_confSummary",
    "round_confSummary_dataframe",
    "round_float_mantissa",
    "stage_confSummary_parquet",
    "write_confSummary_parquet",
]


@cache
def get_wok_data(observatory: str):
    """Returns a Polars frame with wok calibration data.

    Parameters
    ----------
    observatory
        The observatory for which to return the wok data.

    Returns
    -------
    wok_data
        A Polars data frame with the combined positioner table,
        wok coordinates, and fibre assignments.

    """

    positionerTable = polars.from_pandas(calibration.positionerTable.reset_index())
    wokCoords = polars.from_pandas(calibration.wokCoords.reset_index())
    fibre_ass = polars.from_pandas(calibration.fiberAssignments.reset_index())

    if positionerTable is None or wokCoords is None or fibre_ass is None:
        raise ValueError("FPS calibrations not loaded.")

    # Consolidate both tables. Reject duplicate (_right) columns.
    wok_data = (
        positionerTable.join(
            wokCoords,
            on=["site", "holeID"],
            how="inner",
        )
        .join(
            fibre_ass,
            on=["site", "holeID"],
            how="inner",
        )
        .select(~polars.selectors.ends_with("_right"))
    )

    return wok_data.filter(polars.col("site") == observatory).sort("holeID")


async def create_random_configuration(
    fps: FPS,
    seed: int | None = None,
    safe=True,
    uniform: tuple[float, ...] | None = None,
    collision_buffer: float | None = None,
    max_deadlocks: int = 6,
    deadlock_retries: int = 5,
    n_failed: int = 0,
    max_retries: int = 5,
    path_generation_mode: str | None = None,
    sea_anemone: bool = False,
    **kwargs,
):
    """Creates a random configuration using Kaiju."""

    from jaeger.target.configuration import ManualConfiguration

    seed = seed or numpy.random.randint(0, 1000000)
    numpy.random.seed(seed)

    robot_grid = get_robot_grid(fps, seed=seed, collision_buffer=collision_buffer)

    alphaL, betaL = config["kaiju"]["lattice_position"]

    # We use Kaiju for convenience in the non-safe mode.
    for robot in robot_grid.robotDict.values():
        if robot.isOffline:
            continue

        if sea_anemone:
            # configuration with robot arms mostly extended
            # and pointing generally radially outward
            # intended for fvc calibration
            theta = numpy.degrees(numpy.arctan2(robot.yPos, robot.xPos))
            alpha = (theta + 90) % 360
            alpha = max(alpha, 5)
            alpha = min(alpha, 355)

            robot.setAlphaBeta(alpha + numpy.random.uniform(-3, 3), 9)

        elif uniform is not None:
            alpha0, alpha1, beta0, beta1 = uniform
            robot.setAlphaBeta(
                numpy.random.uniform(alpha0, alpha1),
                numpy.random.uniform(beta0, beta1),
            )

        else:
            if safe:
                safe_mode = config["safe_mode"]
                if isinstance(safe_mode, bool) or safe_mode is None:
                    safe_mode = {"min_beta": 165, "max_beta": 175}

                robot.setAlphaBeta(
                    numpy.random.uniform(0, 359.9),
                    numpy.random.uniform(
                        safe_mode["min_beta"],
                        175.0,
                    ),
                )

            else:
                robot.setXYUniform()

        robot.setDestinationAlphaBeta(alphaL, betaL)

    # Confirm that the configuration is valid. This should only matter
    # for full range random configurations.
    try:
        robot_grid, _ = await decollide_in_executor(robot_grid, simple=True)
        grid_data = {
            robot.id: (robot.alpha, robot.beta)
            for robot in robot_grid.robotDict.values()
        }
    except JaegerError:
        raise JaegerError("Decollision failed. Cannot create random configuration.")

    speed = get_trajectory_speed()
    to_, from_, did_fail, deadlocks = await get_path_pair_in_executor(
        robot_grid,
        path_generation_mode=path_generation_mode,
        speed=speed,
    )

    # If too many deadlocks, just try a new seed.
    n_deadlock = len(deadlocks)
    if did_fail and n_deadlock > max_deadlocks:
        if n_failed >= max_retries:
            raise JaegerError("Reached the limit of retries.")

        log.warning("Too many deadlocked robots. Trying new seed.")
        return await create_random_configuration(
            fps,
            safe=safe,
            uniform=uniform,
            collision_buffer=collision_buffer,
            max_deadlocks=max_deadlocks,
            deadlock_retries=deadlock_retries,
            n_failed=n_failed + 1,
            max_retries=max_retries,
            path_generation_mode=path_generation_mode,
            sea_anemone=sea_anemone,
            **kwargs,
        )

    if did_fail and n_deadlock > 0:
        # Now the fun part, if there are only a few deadlocks, try assigning them
        # a random position.
        log.warning(f"Found {n_deadlock} deadlocked robots. Trying to unlock.")
        for nn in range(1, deadlock_retries + 1):
            log.info(f"Retry {nn} out of {deadlock_retries}.")

            to_replace_robot = numpy.random.choice(deadlocks)

            robot_grid = get_robot_grid(
                fps,
                seed=seed + 1,
                collision_buffer=collision_buffer,
            )

            for robot in robot_grid.robotDict.values():
                if robot.isOffline:
                    continue

                if robot.id == to_replace_robot:
                    robot.setXYUniform()
                else:
                    robot.setAlphaBeta(*grid_data[robot.id])

            try:
                robot_grid, _ = await decollide_in_executor(robot_grid, simple=True)
                grid_data = {
                    robot.id: (robot.alpha, robot.beta)
                    for robot in robot_grid.robotDict.values()
                }
            except JaegerError:
                raise JaegerError(
                    "Failed creating random configuration: cannot remove deadlocks."
                )

            to_, from_, did_fail, deadlocks = await get_path_pair_in_executor(
                robot_grid,
                path_generation_mode=path_generation_mode,
                speed=speed,
            )
            if did_fail is False:
                log.info("Random configuration has been unlocked.")
                break
            else:
                log.info(f"{len(deadlocks)} deadlocks remaining.")

            if nn == deadlock_retries:
                log.warning("Failed unlocking. Trying new seed.")
                return await create_random_configuration(
                    fps,
                    seed=seed + 1,
                    safe=safe,
                    uniform=uniform,
                    collision_buffer=collision_buffer,
                    max_deadlocks=max_deadlocks,
                    deadlock_retries=deadlock_retries,
                    n_failed=n_failed + 1,
                    max_retries=max_retries,
                    path_generation_mode=path_generation_mode,
                    sea_anemone=sea_anemone,
                    **kwargs,
                )

    # Build an assignment dictionary.
    data = {}
    for pid in grid_data:
        data[pid] = (grid_data[pid][0], grid_data[pid][1])

    configuration = ManualConfiguration(data, fps.observatory, **kwargs)
    configuration.to_destination = to_
    configuration.from_destination = from_
    configuration.trajectory_speed = speed

    return configuration


def copy_summary_file(
    configuration_id0: int,
    configuration_id1: int,
    design_id1: int | None = None,
    flavour: str = "",
    write_parquet: bool | None = None,
):
    """Copies a summary file optionally modifying its design_id.

    If ``write_parquet`` is `True` (or `None` and
    ``configuration.summary_files.write_parquet`` is `True`), a Parquet version of
    the new summary file is written next to it and, if the S3 bucket option is
    enabled, copied to the S3 staging directory.

    """

    orig_file = jaeger.target.Configuration._get_summary_file_path(
        configuration_id0,
        config["observatory"],
        flavour,
    )

    if not os.path.exists(orig_file):
        return

    new_file = jaeger.target.Configuration._get_summary_file_path(
        configuration_id1,
        config["observatory"],
        flavour,
    )

    new_path = pathlib.Path(new_file)
    new_path.parent.mkdir(parents=True, exist_ok=True)

    with open(orig_file, "r") as fd:
        summary_data = fd.read()
        summary_data = re.sub(
            r"(configuration_id\s)[0-9]+",
            rf"\g<1>{configuration_id1}",
            summary_data,
        )

    if design_id1:
        summary_data = re.sub(
            rf"confSummary(F?)\-{configuration_id0}\.par",
            rf"confSummary\g<1>-{configuration_id1}.par",
            summary_data,
        )

        summary_data = re.sub(
            r"(design_id\s)[0-9]+",
            rf"\g<1>{design_id1}",
            summary_data,
        )

        summary_data = re.sub(
            r"cloned_from -999",
            f"cloned_from {configuration_id0}",
            summary_data,
        )

    with open(new_path, "w") as f:
        f.write(summary_data)

    # If skies were assigned to the original summary file, the S flavour of the
    # original file is a link to it. Do the same for the new file.
    link_S = os.path.islink(get_confSummaryS_path(orig_file))
    if link_S:
        try:
            link_confSummaryS(new_path)
        except Exception as err:
            log.warning(f"Failed creating the S flavour link for {new_path!s}: {err}")

    if write_parquet is None:
        write_parquet = get_summary_files_config().get("write_parquet", True)

    if write_parquet:
        try:
            header, fibermap = _read_confSummary_raw(new_path)
            parquet_path = write_confSummary_parquet(
                confSummary_to_dataframe(header, fibermap, flavour=flavour),
                new_path.with_suffix(".parquet"),
            )
        except Exception as err:
            log.warning(f"Failed writing Parquet summary file: {err}")
            return

        if link_S:
            try:
                link_confSummaryS(parquet_path)
            except Exception as err:
                log.warning(
                    f"Failed creating the S flavour link for {parquet_path!s}: {err}"
                )

        try:
            stage_confSummary_parquet(parquet_path, configuration_id1, flavour)
        except Exception as err:
            log.warning(f"Failed staging Parquet summary file for S3: {err}")


def _read_confSummary_raw(path: str | os.PathLike) -> tuple[dict, numpy.ndarray]:
    """Reads a Yanny summary file without converting the header values."""

    y = yanny(str(path))
    header = dict(y)
    fibermap = header.pop("FIBERMAP")

    return header, fibermap


def read_confSummary(
    input: str | pathlib.Path | int,
    flavour: str = "",
    observatory: str | None = None,
) -> tuple[dict, polars.DataFrame]:
    """Reads a configuration summary file and returns the header and data frame.

    If ``input`` is a configuration ID, the file is located in ``$SDSSCORE_DIR``
    for the given ``observatory`` (defaults to the current observatory).

    """

    from jaeger.target.configuration import BaseConfiguration

    if isinstance(input, (str, pathlib.Path)):
        path = input
    else:
        path = BaseConfiguration._get_summary_file_path(
            input,
            observatory or config["observatory"],
            flavour,
        )

    if not os.path.exists(str(path)):
        raise FileNotFoundError(f"{path} does not exist.")

    y = yanny(str(path))
    header = dict(y)

    fibermap = header.pop("FIBERMAP")

    df = polars.DataFrame(fibermap)
    df = df.with_columns(polars.selectors.binary().cast(polars.String()))

    for key, value in header.items():
        try:
            header[key] = int(value)
        except ValueError:
            try:
                header[key] = float(value)
            except ValueError:
                pass

    return header, df.sort(["positionerId", "fiberType"])


def get_fibermap_table(length: int) -> tuple[numpy.ndarray, dict]:
    """Returns a stub for the FIBERMAP table and a default entry,"""

    names, formats, defaults = zip(*CONFSUMMARY_FIBER_MAP_SCHEMA)

    fibermap = numpy.empty((length,), dtype={"names": names, "formats": formats})

    # Define a default row with all set to "" or -999. depending on column data type.
    default = {}
    for i in range(len(names)):
        name = names[i]
        default[name] = defaults[i]

    return (fibermap, default)


def get_summary_files_config() -> dict[str, Any]:
    """Returns the ``configuration.summary_files`` section of the configuration."""

    return config["configuration"].get("summary_files", None) or {}


def get_confSummaryS_path(path: str | os.PathLike) -> pathlib.Path:
    """Returns the path of the S flavour of a summary file.

    For example, for ``confSummary-1234.par`` returns ``confSummaryS-1234.par``,
    and for ``confSummaryF-1234.parquet`` returns ``confSummaryFS-1234.parquet``.

    """

    path = pathlib.Path(path)

    match = re.match(r"^(confSummaryF?)-(.+)$", path.name)
    if not match:
        raise ValueError(f"{path.name} is not a confSummary or confSummaryF file.")

    return path.with_name(f"{match.group(1)}S-{match.group(2)}")


def link_confSummaryS(path: str | os.PathLike) -> pathlib.Path:
    """Creates the S flavour of a summary file as a link to the file.

    The ``confSummaryS`` and ``confSummaryFS`` files are versions of the summary
    files in which the unassigned APOGEE fibres that are valid skies have been
    assigned a sky carton. When ``jaeger`` assigns those skies when it writes the
    summary file, the S flavour is a link to the summary file, so that code that
    uses the S flavour still finds it. The link is relative, and any existing file
    or link with the same name is replaced.

    Parameters
    ----------
    path
        The path to the ``confSummary`` or ``confSummaryF`` file (Yanny or Parquet).

    Returns
    -------
    path
        The path to the link.

    """

    path = pathlib.Path(path)
    link_path = get_confSummaryS_path(path)

    # Create the link with a temporary name and rename it so that the replacement
    # is atomic.
    tmp_path = link_path.with_name(f".{link_path.name}.tmp")
    tmp_path.unlink(missing_ok=True)

    try:
        os.symlink(path.name, tmp_path)
        os.replace(tmp_path, link_path)
    finally:
        tmp_path.unlink(missing_ok=True)

    return link_path


def get_confSummary_staging_path(
    configuration_id: int,
    flavour: str = "",
    staging_dir: str | os.PathLike | None = None,
) -> pathlib.Path:
    """Returns the path to a Parquet ``confSummary`` file in the S3 staging directory.

    Parquet files are stored flat in the staging directory (i.e., not in the
    hundred/thousands directory tree used for the Yanny files). A separate
    process uploads the files in the staging directory to the S3 bucket.

    Parameters
    ----------
    configuration_id
        The configuration ID.
    flavour
        The flavour of the summary file, e.g., ``""`` or ``"F"``.
    staging_dir
        The staging directory. If `None`, uses the value of
        ``configuration.summary_files.s3_staging_dir``.

    """

    if staging_dir is None:
        staging_dir = get_summary_files_config().get("s3_staging_dir", None)

    if not staging_dir:
        raise JaegerError("The S3 staging directory is not set.")

    staging_dir = os.path.expandvars(os.path.expanduser(str(staging_dir)))

    return (
        pathlib.Path(staging_dir) / f"confSummary{flavour}-{configuration_id}.parquet"
    )


def round_float_mantissa(values: polars.Series, bits: int) -> polars.Series:
    """Rounds the mantissa of a float64 series to a number of bits.

    The explicitly stored mantissa of each value (52 bits) is rounded to the
    nearest value with ``bits`` significant bits, with the remaining bits set to
    zero. The relative error introduced is at most ``2**-(bits + 1)``. The values
    are still float64 but the zeroed bits make them much more compressible. Null,
    NaN, and infinite values are not modified, and the rounding is idempotent.

    Parameters
    ----------
    values
        The float64 series to round.
    bits
        The number of mantissa bits to keep, between 1 and 52.

    Returns
    -------
    series
        The series with the rounded values.

    """

    if values.dtype != polars.Float64:
        raise ValueError(f"expected a Float64 series, got {values.dtype}.")
    if bits < 1 or bits > 52:
        raise ValueError("bits must be between 1 and 52.")

    if bits == 52 or values.len() == 0:
        return values

    array = values.to_numpy().astype(numpy.float64, copy=True)
    as_int = array.view(numpy.uint64)

    drop = 52 - bits
    half = numpy.uint64(1 << (drop - 1))
    mask = numpy.uint64((2**64 - 1) ^ ((1 << drop) - 1))

    # Rounding half up on the magnitude. A carry into the exponent is the correct
    # result (the value rounds up to the next power of two).
    finite = numpy.isfinite(array)
    as_int[finite] = (as_int[finite] + half) & mask

    rounded = polars.Series(values.name, array, nan_to_null=False)

    return rounded.set(values.is_null(), None)


def round_confSummary_dataframe(data: polars.DataFrame) -> polars.DataFrame:
    """Rounds the mantissa of the confSummary columns to reduce their size.

    Rounds the columns in `.CONFSUMMARY_PARQUET_ROUNDED_COLUMNS` (if present) to
    `.CONFSUMMARY_PARQUET_MANTISSA_BITS` mantissa bits using `.round_float_mantissa`.

    """

    columns = [col for col in CONFSUMMARY_PARQUET_ROUNDED_COLUMNS if col in data]

    return data.with_columns(
        round_float_mantissa(data[col], CONFSUMMARY_PARQUET_MANTISSA_BITS)
        for col in columns
    )


def confSummary_to_dataframe(
    header: Mapping[str, Any],
    fibermap: polars.DataFrame | numpy.ndarray | Table,
    flavour: str = "",
) -> polars.DataFrame:
    """Creates a data frame for the Parquet ``confSummary`` files.

    The data frame contains the header keywords as columns followed by the
    ``FIBERMAP`` columns, and its schema is `.CONFSUMMARY_PARQUET_SCHEMA`. The same
    schema is used for all flavours of the summary files; header keywords that
    are not present (e.g., the FVC keywords in ``confSummary``) are set to null.
    Values that indicate missing data (``-999``, empty strings, etc.) are
    replaced with nulls. A ``flavour`` column with the suffix of the summary
    file (``""`` for ``confSummary``, ``"F"`` for ``confSummaryF``, etc.) is
    added after ``configuration_id``; it is never null. The mantissa of the
    computed coordinate columns is rounded with `.round_confSummary_dataframe`
    to reduce the size of the files.

    Parameters
    ----------
    header
        The header keyword-values of the summary file.
    fibermap
        The ``FIBERMAP`` table of the summary file.
    flavour
        The flavour of the summary file: ``""``, ``"F"``, ``"S"``, or ``"FS"``.

    Returns
    -------
    dataframe
        The data frame with the summary file data.

    """

    if isinstance(fibermap, Table):
        fibermap = fibermap.as_array()
    if isinstance(fibermap, numpy.ndarray):
        fibermap = polars.DataFrame(fibermap)

    data = fibermap.with_columns(polars.selectors.binary().cast(polars.String()))

    # The flavour is not a keyword in the Yanny files but it is part of the
    # Parquet header schema.
    header = {**header, "flavour": flavour}

    unknown_keys = [key for key in header if key not in CONFSUMMARY_HEADER_SCHEMA]
    if len(unknown_keys) > 0:
        log.warning(
            "The following header keywords are not part of the Parquet "
            f"confSummary schema and will be ignored: {unknown_keys}"
        )

    header_columns: list[polars.Expr] = []
    for key, dtype in CONFSUMMARY_HEADER_SCHEMA.items():
        value = header.get(key, None)
        if isinstance(value, bytes):
            value = value.decode()
        if isinstance(value, numpy.generic):
            value = value.item()
        header_columns.append(polars.lit(value).cast(dtype).alias(key))

    data = data.with_columns(header_columns)

    # Add missing FIBERMAP columns (e.g., from old summary files) as nulls.
    missing = [col for col in CONFSUMMARY_PARQUET_SCHEMA if col not in data.columns]
    if len(missing) > 0:
        log.warning(f"Missing confSummary columns will be set to null: {missing}")
        data = data.with_columns(polars.lit(None).alias(col) for col in missing)

    # Enforce the schema and column order.
    data = data.select(list(CONFSUMMARY_PARQUET_SCHEMA)).cast(
        CONFSUMMARY_PARQUET_SCHEMA  # type: ignore
    )

    # Replace values that indicate missing data with nulls.
    null_exprs: list[polars.Expr] = []
    for column, dtype in CONFSUMMARY_PARQUET_SCHEMA.items():
        if column == "flavour":
            # The flavour of a normal confSummary is an empty string, not a null.
            continue

        extra_values = CONFSUMMARY_PARQUET_NULL_VALUES.get(column, [])

        if dtype.is_numeric():
            expr = polars.col(column)
            if dtype.is_float():
                expr = expr.fill_nan(None)
            null_exprs.append(expr.replace([-999, *extra_values], None))
        elif dtype == polars.String:
            expr = polars.col(column).replace(["", *extra_values], None)
            null_exprs.append(expr)
        elif isinstance(dtype, polars.Array) and dtype.inner.is_float():
            element = polars.element().fill_nan(None).replace(-999, None)
            null_exprs.append(polars.col(column).arr.eval(element))

    data = data.with_columns(null_exprs)
    data = round_confSummary_dataframe(data)

    return data.sort(["positionerId", "fiberType"])


def confSummary_to_dict(
    header: Mapping[str, Any],
    fibermap: numpy.ndarray | Table,
) -> dict[str, dict[str, Any]]:
    """Converts the ``confSummary`` data to a JSON-serialisable dictionary.

    Parameters
    ----------
    header
        The header keyword-values of the summary file.
    fibermap
        The ``FIBERMAP`` table of the summary file.

    Returns
    -------
    data
        A dictionary with keys ``header``, with the header keyword-values, and
        ``fibermap``, a mapping of column name to the list of values for all the
        fibres. Null and non-finite values are replaced with -999, as in the
        ``confSummary`` files.

    """

    def to_native(value: Any) -> Any:
        if value is None:
            return -999
        if isinstance(value, numpy.ndarray):
            return [to_native(item) for item in value]
        if isinstance(value, numpy.float32):
            # Use the shortest representation instead of the float64 expansion.
            value = float(str(value))
        elif isinstance(value, numpy.generic):
            value = value.item()
        if isinstance(value, float) and not numpy.isfinite(value):
            return -999.0
        return value

    table = numpy.asarray(fibermap)

    return {
        "header": {key: to_native(value) for key, value in header.items()},
        "fibermap": {
            name: [to_native(value) for value in table[name]]
            for name in table.dtype.names or ()
        },
    }


def write_confSummary_parquet(
    data: polars.DataFrame,
    path: str | os.PathLike,
) -> pathlib.Path:
    """Writes a Parquet ``confSummary`` file.

    The file is first written to a temporary file in the same directory and then
    moved to its final location, so that processes watching the directory never
    see a partially written file. Existing files are overwritten. The file is
    compressed with zstd at level `.CONFSUMMARY_PARQUET_COMPRESSION_LEVEL`.

    Parameters
    ----------
    data
        The data frame to write, usually the output of `.confSummary_to_dataframe`.
    path
        The path where to write the file.

    Returns
    -------
    path
        The path to the written file.

    """

    path = pathlib.Path(os.path.expandvars(os.path.expanduser(str(path))))
    path.parent.mkdir(parents=True, exist_ok=True)

    tmp_path = path.with_name(f".{path.name}.tmp")

    try:
        data.write_parquet(
            tmp_path,
            compression="zstd",
            compression_level=CONFSUMMARY_PARQUET_COMPRESSION_LEVEL,
        )
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)

    return path


def stage_confSummary_parquet(
    path: str | os.PathLike,
    configuration_id: int,
    flavour: str = "",
    use_s3_bucket: bool | None = None,
) -> pathlib.Path | None:
    """Copies a Parquet ``confSummary`` file to the S3 staging directory.

    The file is copied with the same atomic write strategy as
    `.write_confSummary_parquet`. Existing files are overwritten.

    Parameters
    ----------
    path
        The path to the Parquet file to stage.
    configuration_id
        The configuration ID.
    flavour
        The flavour of the summary file, e.g., ``""`` or ``"F"``.
    use_s3_bucket
        Whether to stage the file. If `None`, uses the value of
        ``configuration.summary_files.use_s3_bucket``. If `False`, does nothing.

    Returns
    -------
    path
        The path to the staged file, or `None` if the file was not staged.

    """

    if use_s3_bucket is None:
        use_s3_bucket = get_summary_files_config().get("use_s3_bucket", False)

    if not use_s3_bucket:
        return None

    staging_path = get_confSummary_staging_path(configuration_id, flavour)
    staging_path.parent.mkdir(parents=True, exist_ok=True)

    tmp_path = staging_path.with_name(f".{staging_path.name}.tmp")

    try:
        shutil.copyfile(path, tmp_path)
        os.replace(tmp_path, staging_path)
    finally:
        tmp_path.unlink(missing_ok=True)

    return staging_path


def configuration_to_dataframe(
    configuration: BaseConfiguration,
    flavour: str = "",
    headers: dict[str, Any] | None = None,
    fibre_data: polars.DataFrame | None = None,
    write: bool = False,
    write_path: pathlib.Path | os.PathLike | None = None,
) -> polars.DataFrame:
    """Creates a Parquet ``confSummary`` data frame from a configuration.

    See `.confSummary_to_dataframe` for details on the schema.

    Parameters
    ----------
    configuration
        The `.BaseConfiguration` or subclass instance.
    flavour
        The flavour of the summary file, e.g., ``""`` or ``"F"``. Used for the
        ``flavour`` column and to determine the default ``write_path``.
    headers
        A dictionary of header keyword-values that override the default ones.
    fibre_data
        The fibre data to use. If `None`, uses the configuration fibre data.
    write
        Whether to write the dataframe as a Parquet file. If ``write_path`` is
        provided, that path will be used; otherwise it will be written next to
        the Yanny summary file in ``$SDSSCORE_DIR``. The file is not staged
        for upload to the S3 bucket.
    write_path
        The path where to write the dataframe.

    Returns
    -------
    dataframe
        The dataframe with the configuration data.

    """

    header, fibermap = configuration.get_summary_data(
        headers=headers,
        fibre_data=fibre_data,
    )

    data = confSummary_to_dataframe(header, fibermap, flavour=flavour)

    if write:
        if write_path is None:
            if configuration.configuration_id is None:
                raise ValueError("The configuration does not have a configuration_id.")

            summary_path = configuration._get_summary_file_path(
                configuration.configuration_id,
                configuration.assignment.observatory,
                flavour,
            )
            write_path = pathlib.Path(summary_path).with_suffix(".parquet")

        write_confSummary_parquet(data, write_path)

    return data


def get_tonight_targets():
    """Returns a list of ``catalogids`` observed tonight."""

    if connect_database(targetdb.database) is False:
        raise RuntimeError("Cannot connect to database.")

    observatory = config["observatory"]
    mjd = get_sjd(observatory)

    opsdb = f"opsdb_{observatory}"
    df = polars.read_database(
        f"""
        SELECT a2f.catalogid from {opsdb}.assignment_to_focal a2f
            JOIN {opsdb}.configuration c USING (configuration_id)
            JOIN {opsdb}.design_to_status d2s USING (design_id)
        WHERE mjd IS NOT NULL AND mjd >= {mjd}
        """,
        targetdb.database,
    )

    return df
