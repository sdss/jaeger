#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-21
# @Filename: skies.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import os
import pathlib

from typing import TYPE_CHECKING

import numpy
import polars
from astropy import units as uu
from cdshealpix.nested import lonlat_to_healpix


if TYPE_CHECKING:
    import numpy.typing as npt
    from astropy.table import Table


__all__ = ["assign_skies", "is_valid_sky"]


# Program and category assigned to the unassigned fibres that are valid skies.
# These match the values used to generate the confSummaryS files in sdsscore.
SKY_PROGRAM: str = "ops_sky"
SKY_CATEGORY: str = "sky_apogee"


def _get_mask_orders(mask_path: pathlib.Path) -> tuple[int, int]:
    """Returns the HEALPix ``order`` and ``chunk_order`` of a skies mask."""

    orders = (
        polars.scan_parquet(mask_path).select("order", "chunk_order").head(1).collect()
    )

    if orders.height == 0:
        raise ValueError(f"The skies mask {mask_path!s} is empty.")

    order, chunk_order = orders.row(0)
    if order < chunk_order:
        raise ValueError(f"Invalid orders in skies mask {mask_path!s}.")

    return int(order), int(chunk_order)


def is_valid_sky(
    ra: npt.ArrayLike,
    dec: npt.ArrayLike,
    mask_path: str | os.PathLike,
) -> npt.NDArray[numpy.bool_]:
    """Checks if a set of positions are valid skies.

    Uses a HEALPix mask of valid skies generated with ``sdss-skies mask`` (see
    `sdss-rs <https://github.com/sdss/sdss-rs>`__). The mask is a Parquet file
    with a row for each chunk of the sky (the HEALPix cells at ``chunk_order``)
    and a bitmap, in nested order, of the pixels at ``order`` in the chunk that are
    valid skies. Only the chunks that contain the positions are read.

    Parameters
    ----------
    ra,dec
        The coordinates, in degrees, of the positions to check.
    mask_path
        The path to the skies mask Parquet file.

    Returns
    -------
    valid
        A boolean array with the same length as the input coordinates. Positions
        in chunks that are not included in the mask are not valid skies.

    """

    mask_path = pathlib.Path(os.path.expandvars(os.path.expanduser(str(mask_path))))
    if not mask_path.exists():
        raise FileNotFoundError(f"Skies mask {mask_path!s} does not exist.")

    ra = numpy.atleast_1d(numpy.asarray(ra, dtype=numpy.float64))
    dec = numpy.atleast_1d(numpy.asarray(dec, dtype=numpy.float64))

    if ra.shape != dec.shape or ra.ndim != 1:
        raise ValueError("ra and dec must be one-dimensional arrays of equal size.")

    valid = numpy.zeros(len(ra), dtype=bool)
    if len(ra) == 0:
        return valid

    order, chunk_order = _get_mask_orders(mask_path)
    shift = numpy.uint64(2 * (order - chunk_order))
    n_bytes = 4 ** (order - chunk_order) // 8

    pixels = lonlat_to_healpix(ra * uu.deg, dec * uu.deg, order).astype(numpy.uint64)
    chunks = pixels >> shift

    # Read only the rows of the chunks we need. The rows are written sorted by chunk
    # in row groups with statistics, so this does not read the entire file.
    rows = (
        polars.scan_parquet(mask_path)
        .filter(polars.col.chunk.is_in(numpy.unique(chunks).tolist()))
        .select("chunk", "n_valid", "mask")
        .collect()
    )

    for chunk, n_valid, mask in rows.iter_rows():
        selected = chunks == chunk

        # The mask is empty if all or none of the pixels in the chunk are valid.
        if len(mask) == 0:
            valid[selected] = n_valid > 0
            continue

        if len(mask) != n_bytes:
            raise ValueError(f"Invalid mask size for chunk {chunk} in {mask_path!s}.")

        # Bits are stored least significant bit first.
        bits = numpy.frombuffer(mask, dtype=numpy.uint8)
        index = pixels[selected] - (numpy.uint64(chunk) << shift)
        bit = (bits[index // 8] >> (index % 8).astype(numpy.uint8)) & 1
        valid[selected] = bit == 1

    return valid


def assign_skies(
    fibermap: Table,
    mask_path: str | os.PathLike,
    carton: str,
) -> int:
    """Assigns a sky carton to the unassigned APOGEE fibres that are valid skies.

    Selects the APOGEE fibres in a ``confSummary`` ``FIBERMAP`` table that are not
    assigned or on target and have valid coordinates, checks if their positions are
    valid skies with `.is_valid_sky`, and for those that are, sets ``firstcarton``
    to ``carton``, ``program`` to ``ops_sky``, and ``category`` to ``sky_apogee``.
    The selection and values are the same used to generate the ``confSummaryS``
    files in ``sdsscore``.

    Parameters
    ----------
    fibermap
        The ``FIBERMAP`` table of the summary file. Modified in place.
    mask_path
        The path to the skies mask Parquet file.
    carton
        The carton to assign to the fibres that are valid skies.

    Returns
    -------
    n_skies
        The number of fibres to which the sky carton was assigned.

    """

    candidates = (
        (fibermap["assigned"] == 0)
        & (fibermap["on_target"] == 0)
        & (fibermap["fiberType"] == "APOGEE")
        & (fibermap["fiberId"] > 0)
        & (fibermap["ra"] >= 0)
        & (fibermap["dec"] > -999)
    )

    indices = numpy.flatnonzero(candidates)
    if len(indices) == 0:
        return 0

    valid = is_valid_sky(
        fibermap["ra"][indices],
        fibermap["dec"][indices],
        mask_path,
    )

    sky_indices = indices[valid]

    fibermap["firstcarton"][sky_indices] = carton
    fibermap["program"][sky_indices] = SKY_PROGRAM
    fibermap["category"][sky_indices] = SKY_CATEGORY

    return len(sky_indices)
