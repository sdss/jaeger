#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2021-12-31
# @Filename: disable.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

from typing import TYPE_CHECKING

import click

from jaeger import config
from jaeger.target.tools import get_wok_data

from . import JaegerCommandType, jaeger_parser


if TYPE_CHECKING:
    from jaeger import FPS


__all__ = ["disable", "enable"]


def _is_in_wok(fps: FPS, positioner_id: int) -> bool:
    """Checks if a positioner is in the wok calibrations for this observatory.

    Used for positioners that are not connected, for example because the array is
    powered off.

    """

    return positioner_id in get_wok_data(fps.observatory)["positionerID"].to_list()


@jaeger_parser.command()
@click.argument("POSITIONER-IDS", type=int, nargs=-1, required=False)
async def disable(
    command: JaegerCommandType,
    fps: FPS,
    positioner_ids: tuple[int],
):
    """Disables a positioner"""

    permanently_disabled = config["fps"]["disabled_positioners"].copy()
    if config["fps"]["offline_positioners"] is not None:
        permanently_disabled += list(config["fps"]["offline_positioners"].keys())

    if len(positioner_ids) > 0:
        for pid in positioner_ids:
            if pid not in fps:
                if not _is_in_wok(fps, pid):
                    return command.fail(f"Positioner {pid} is not in the array.")

                # FPS.initialise() disables the positioners in fps.disabled
                # when they are found.
                if pid in fps.disabled:
                    command.warning(f"Positioner {pid} is already disabled.")
                else:
                    command.warning(
                        f"Positioner {pid} is not connected. It will be "
                        "disabled when the FPS is initialised."
                    )

                fps.disabled.add(pid)
                continue

            positioner = fps.positioners[pid]

            if positioner.disabled:
                command.warning(f"Positioner {pid} is already disabled.")

            positioner.disabled = True
            fps.disabled.add(positioner.positioner_id)

    manually_disabled: list[int] = []
    for positioner in fps.positioners.values():
        if (
            positioner.offline or positioner.disabled
        ) and positioner.positioner_id not in permanently_disabled:
            manually_disabled.append(positioner.positioner_id)

    # Add positioners that are disabled but not currently connected.
    for pid in fps.disabled:
        if pid not in fps and pid not in permanently_disabled:
            manually_disabled.append(pid)

    return command.finish(
        permanently_disabled=sorted(permanently_disabled),
        manually_disabled=sorted(manually_disabled),
    )


@jaeger_parser.command()
@click.argument("POSITIONER-ID", type=int)
async def enable(command: JaegerCommandType, fps: FPS, positioner_id: int):
    """Enables a positioner"""

    permanently_disabled = config["fps"]["disabled_positioners"].copy()
    if config["fps"]["offline_positioners"] is not None:
        permanently_disabled += list(config["fps"]["offline_positioners"].keys())

    if positioner_id not in fps and not _is_in_wok(fps, positioner_id):
        return command.fail(f"Positioner {positioner_id} is not in the array.")

    if positioner_id in permanently_disabled:
        return command.fail(
            f"Positioner {positioner_id} is permanently disabled and cannot be enabled."
        )

    if positioner_id not in fps:
        if positioner_id not in fps.disabled:
            command.warning(f"Positioner {positioner_id} is not disabled.")

        fps.disabled.discard(positioner_id)

        return command.finish()

    positioner = fps.positioners[positioner_id]

    if positioner.disabled is False and positioner.offline is False:
        command.warning(f"Positioner {positioner_id} is not disabled.")

    positioner.disabled = False
    positioner.offline = False

    return command.finish()
