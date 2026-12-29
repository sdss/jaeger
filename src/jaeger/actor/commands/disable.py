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


def _persist_disabled(
    command: JaegerCommandType,
    fps: FPS,
    positioner_id: int,
    disabled: bool,
    reason: str | None = None,
):
    """Updates the file with the list of manually disabled positioners.

    If the file cannot be written the user is warned but the command does not fail,
    since the positioner has already been disabled or enabled in this session.

    """

    if fps.disabled_state is None:
        return

    try:
        if disabled:
            fps.disabled_state.add(
                positioner_id,
                commander=command.commander_id,
                reason=reason,
            )
        else:
            fps.disabled_state.remove(positioner_id)
    except OSError as err:
        status = "disabled" if disabled else "enabled"
        command.warning(
            f"Positioner {positioner_id} is {status} but the change will not persist "
            f"after a restart. Failed writing {fps.disabled_state.path}: {err}"
        )


@jaeger_parser.command()
@click.argument("POSITIONER-IDS", type=int, nargs=-1, required=False)
@click.option(
    "--temporary",
    is_flag=True,
    help="Disable the positioners only until jaeger is restarted. Does not affect "
    "positioners that are already persistently disabled.",
)
@click.option(
    "--reason",
    type=str,
    help="Why the positioners are being disabled. Saved with the list of disabled "
    "positioners.",
)
async def disable(
    command: JaegerCommandType,
    fps: FPS,
    positioner_ids: tuple[int],
    temporary: bool = False,
    reason: str | None = None,
):
    """Disables a positioner. Persists across restarts unless --temporary is used."""

    permanently_disabled = config["fps"]["disabled_positioners"].copy()
    if config["fps"]["offline_positioners"] is not None:
        permanently_disabled += list(config["fps"]["offline_positioners"].keys())

    if len(positioner_ids) > 0:
        for pid in positioner_ids:
            # Positioners disabled in the configuration file are not persisted.
            persist = not temporary and pid not in permanently_disabled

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
                if persist:
                    _persist_disabled(command, fps, pid, True, reason=reason)

                continue

            positioner = fps.positioners[pid]

            if positioner.disabled:
                command.warning(f"Positioner {pid} is already disabled.")

            positioner.disabled = True
            fps.disabled.add(positioner.positioner_id)
            if persist:
                _persist_disabled(command, fps, pid, True, reason=reason)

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
@click.argument("POSITIONER-IDS", type=int, nargs=-1, required=True)
async def enable(
    command: JaegerCommandType,
    fps: FPS,
    positioner_ids: tuple[int, ...],
):
    """Enables one or more positioners.

    If any of the positioners cannot be enabled the command fails and none of them
    are enabled.

    """

    permanently_disabled = config["fps"]["disabled_positioners"].copy()
    if config["fps"]["offline_positioners"] is not None:
        permanently_disabled += list(config["fps"]["offline_positioners"].keys())

    # Check all the positioners before enabling any of them.
    for pid in positioner_ids:
        # A restored positioner may have been removed from the array. Allow to enable
        # it so that it can be removed from the list.
        if pid not in fps and pid not in fps.disabled and not _is_in_wok(fps, pid):
            return command.fail(f"Positioner {pid} is not in the array.")

        if pid in permanently_disabled:
            return command.fail(
                f"Positioner {pid} is permanently disabled and cannot be enabled."
            )

    for pid in positioner_ids:
        if pid not in fps:
            if pid not in fps.disabled:
                command.warning(f"Positioner {pid} is not disabled.")

            fps.disabled.discard(pid)
            _persist_disabled(command, fps, pid, False)

            continue

        positioner = fps.positioners[pid]

        if positioner.disabled is False and positioner.offline is False:
            command.warning(f"Positioner {pid} is not disabled.")

        positioner.disabled = False
        positioner.offline = False
        _persist_disabled(command, fps, pid, False)

    return command.finish()
