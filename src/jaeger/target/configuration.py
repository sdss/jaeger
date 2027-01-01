#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2021-11-10
# @Filename: configuration.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import json
import logging
import os
import pathlib
import shutil
from copy import deepcopy
from time import time

from typing import TYPE_CHECKING, Literal, TypeVar

import numpy
import polars
import polars.selectors as cs
from astropy.table import Table
from astropy.time import Time

from coordio import (
    ICRS,
    Observed,
    PositionerApogee,
    PositionerBoss,
)
from coordio import __version__ as coordio_version
from coordio.defaults import (
    INST_TO_WAVE,
    calibration,
)
from kaiju import __version__ as kaiju_version
from sdsstools._vendor.yanny import write_ndarray_to_yanny
from sdsstools.time import get_sjd

from jaeger import FPS, config, log
from jaeger import __version__ as jaeger_version
from jaeger.exceptions import JaegerError, TrajectoryError
from jaeger.ieb import IEB
from jaeger.kaiju import (
    decollide_in_executor,
    dump_robot_grid,
    get_path_pair_in_executor,
    get_robot_grid,
    get_snapshot_async,
    get_trajectory_speed,
    load_robot_grid,
    rescale_trajectory,
    warn,
)
from jaeger.target.assignment import Assignment, BaseAssignment, ManualAssignment
from jaeger.target.skies import assign_skies as assign_skies_to_fibermap
from jaeger.target.tools import (
    confSummary_to_dataframe,
    copy_summary_file,
    get_confSummaryS_path,
    get_fibermap_table,
    get_summary_files_config,
    get_wok_data,
    link_confSummaryS,
    stage_confSummary_parquet,
    write_confSummary_parquet,
)
from jaeger.utils import Timer
from jaeger.utils.database import connect_database, opsdb, targetdb
from jaeger.utils.helpers import run_in_executor


if TYPE_CHECKING:
    from clu import Command

    from jaeger.actor import JaegerActor
    from jaeger.kaiju import TrajectoryType
    from jaeger.target.assignment import NewPositionsType
    from jaeger.target.design import Design


__all__ = [
    "BaseConfiguration",
    "Configuration",
    "DitheredConfiguration",
    "ManualConfiguration",
]

PositionerType = PositionerApogee | PositionerBoss
AssignmentType = TypeVar(
    "AssignmentType",
    bound=BaseAssignment,
    covariant=True,
)


def _value_or_missing(value: float | None, missing: float = -999.0) -> float:
    """Returns ``missing`` if the value is `None` or NaN, otherwise the value."""

    if value is None or numpy.isnan(value):
        return missing

    return value


class BaseConfiguration[AssignmentType: BaseAssignment]:
    """A base configuration class."""

    assignment: AssignmentType
    epoch: float | None

    def __init__(self, fps: FPS | None = None, scale: float | None = None):
        if len(calibration.positionerTable) == 0:
            raise ValueError("FPS calibrations not loaded or the array is empty.")

        # Configuration ID is None until we insert in the database.
        # Once set, it cannot be changed.
        self.configuration_id: int | None = None
        self._summary_file: str | None = None

        self.scale = scale or 1.0

        # Whether the configuration is a dither. If True, there will be a base
        # configuration from which we dithered and the trajectory will be applied
        # ignoring collisions and with early exit for deadlocks.
        self.parent_configuration: BaseConfiguration | None = None
        self.is_dither: bool = False

        self.is_cloned: bool = False
        self.cloned_from: int | None = None

        self.design: Design | None = None
        self.design_id: int | None = None

        self.extra_summary_data = {}

        # Whether to write the Parquet confSummary files for this configuration.
        # If None, uses the value in the configuration file.
        self.write_summary_parquet: bool | None = None

        # Whether to assign a sky carton to the unassigned APOGEE fibres that are
        # valid skies when writing the summary files. If None, uses the value in
        # the configuration file.
        self.assign_skies: bool | None = None

        self.fps = fps

        with Timer() as timer:
            self.robot_grid = self._initialise_grid()
        log.debug(f"Initialised robot grid in {timer.elapsed:.2f} seconds.")

        self.command: Command[JaegerActor] | None = None

        self._decollided: list[int] = []

        self.to_destination: TrajectoryType = None
        self.from_destination: TrajectoryType = None

        # A trajectory from the positions of the robots when the configuration was
        # preloaded to the targets, without folding. See Configuration.get_offset_paths.
        self.offset_trajectory: TrajectoryType = None

        # The kaiju speed with which the trajectories were generated.
        self.trajectory_speed: float | None = None

        self.created_time = time()
        self.executed: bool = False

    def __deepcopy__(self, memo):
        cls = self.__class__
        result = cls.__new__(cls)
        memo[id(self)] = result
        for k, v in self.__dict__.items():
            if k in ["robot_grid", "command"]:
                v = None
            setattr(result, k, deepcopy(v, memo))
        return result

    @property
    def fibre_data(self):
        """Returns the fibre data from the assignment data object."""

        return self.assignment.fibre_data

    @fibre_data.setter
    def fibre_data(self, value: polars.DataFrame):
        """Sets the fibre data in the assignment data object."""

        self.assignment.fibre_data = value

    def update_trajectory_speed(self):
        """Rescales the stored trajectories if the speed has changed.

        Must be called before sending a stored trajectory, since the speed may have
        been modified after the trajectory was generated.

        """

        speed = get_trajectory_speed()
        if self.trajectory_speed is None or self.trajectory_speed == speed:
            return

        self.to_destination, self.from_destination, self.offset_trajectory = (
            rescale_trajectory(trajectory, self.trajectory_speed, speed)
            for trajectory in (
                self.to_destination,
                self.from_destination,
                self.offset_trajectory,
            )
        )
        self.trajectory_speed = speed

    async def clone(
        self,
        design_id: int | None = None,
        copy_summary_F: bool = False,
        write_to_database: bool = True,
        write_summary: bool = True,
    ) -> BaseConfiguration:
        """Clones a configuration.

        Parameters
        ----------
        design_id
            If set, modifies the ``design_id`` in the configuration `.Design`
            instance and copied summary files.
        copy_summary_F
            If `True` and a `confSummaryF` exists for the current configuration,
            copies it with the newly assigned configuration_id.
        write_to_database
            Write new configuration to database
        write_summary
            Write summary file for the new configuration.

        Returns
        -------
        configuration
            The cloned configuration.

        """

        assert self.configuration_id is not None, "configuration_id not set."

        original_configuration_id = self.configuration_id

        new = self.copy()
        new.robot_grid = self.robot_grid

        new.configuration_id = None
        new.is_cloned = True
        new.cloned_from = original_configuration_id

        # The robots are already at the targets.
        new.offset_trajectory = None

        if design_id is not None and new.design_id is not None:
            if new.design:
                new.design.design_id = design_id
            new.design_id = design_id

        if write_to_database:
            new.write_to_database()

        if write_to_database and write_summary:
            temperature = await self.get_temperature()
            await new.write_summary_async(
                headers={
                    "cloned_from": new.cloned_from,
                    "temperature": temperature,
                }
            )

        if write_to_database and copy_summary_F:
            assert new.configuration_id is not None
            copy_summary_file(
                original_configuration_id,
                new.configuration_id,
                new.design_id,
                "F",
                write_parquet=new.write_summary_parquet,
            )

        return new

    def copy(self):
        """Returns a deep copy of the configuration instance. Drops the robot grid."""

        return deepcopy(self)

    def set_command(self, command: Command[JaegerActor] | None):
        """Sets the command to which to output messages."""

        self.command = command

    def log(self, msg: str, level=logging.INFO, to_command: bool = True):
        """Log message to the log and command."""

        log.log(level, msg)

        if to_command and self.command and self.command.status.is_done is False:
            if level == logging.DEBUG:
                self.command.debug(msg)
            elif level == logging.INFO:
                self.command.info(msg)
            elif level == logging.WARNING:
                self.command.warning(msg)
            elif level == logging.ERROR:
                self.command.error(msg)

    def _initialise_grid(self, collision_buffer: float | None = None):
        """Create a robot grid."""

        fps = self.fps or FPS.get_instance()

        self.robot_grid = get_robot_grid(fps, collision_buffer=collision_buffer)

        return self.robot_grid

    def __repr__(self):
        return f"<Configuration (configuration_id={self.configuration_id}>"

    async def get_temperature(self):
        """Returns the T3 temperature."""

        fps = self.fps or FPS.get_instance()
        assert isinstance(fps, FPS), "FPS instance not initialised."

        if fps and isinstance(fps.ieb, IEB):
            temp: float = (await fps.ieb.read_device("T3"))[0]
        else:
            temp = -999.0

        return round(temp, 1)

    def recompute_coordinates(self, epoch: float | None = None):
        """Recalculates the coordinates.

        Parameters
        ----------
        epoch
            The Julian Date for which to compute the coordinates.

        """

        if self.configuration_id is not None:
            raise JaegerError(
                "Cannot recompute coordinates once the configuration ID has been set."
            )

        self.assignment.compute_coordinates(epoch=epoch)

        assert self.assignment.site.time
        self.epoch = self.assignment.site.time.jd

    async def get_paths(
        self,
        collision_buffer: float | None = None,
        decollide: bool = True,
        simple_decollision: bool = False,
        resolve_deadlocks: bool = True,
        n_deadlock_retries: int = 5,
        path_generation_mode: str | None = None,
        force: bool = False,
    ) -> dict:
        """Returns a trajectory dictionary from the folded position.

        Also stores the to destination trajectory so that it can be
        used later to return to folded position.

        Parameters
        ----------
        collision_buffer
            The collision buffer to use when generating paths. If `None`, defaults
            to the configuration file value.
        decollide
            Runs the decollision routine.
        simple_decollision
            If `True`, runs `decollideGrid()` without trying to prioritise and
            minimise what robots move.
        resolve_deadlocks
            Whether to solve for deadlocks after decollision.
        n_deadlock_retries
            How many times to try solving deadlocks.
        path_generation_mode
            The path generation mode, either ``'greedy'`` or ``'mdp'``. If not
            defined, uses the default path generation mode.
        force
            If `False`, fails if the robot grid is deadlocked. Always fails if there
            are collisions.

        Returns
        -------
        from_destination
            Returns the ``from destination`` trajectory (usually from lattice to
            targets).

        """

        assert isinstance(self, BaseConfiguration)

        # Just to be sure, reinitialise the grid.
        self.robot_grid = self._initialise_grid(collision_buffer=collision_buffer)

        alpha0, beta0 = config["kaiju"]["lattice_position"]

        # Assign positions to all the assigned, valid targets.
        # TODO: remove disabled from here.
        valid = self.fibre_data.filter(polars.col.assigned & polars.col.valid)

        self.log(
            f"Assigned targets {self.fibre_data['assigned'].sum()}. "
            f"Valid targets {len(valid)}."
        )

        invalid = []
        for robot in self.robot_grid.robotDict.values():
            if robot.isOffline:
                self.fibre_data = self.fibre_data.with_columns(
                    polars.when(polars.col.positioner_id == robot.id)
                    .then(True)
                    .otherwise(polars.col.offline)
                    .alias("offline")
                )
                invalid.append(robot.id)
                continue

            if robot.id not in valid["positioner_id"]:
                robot.setAlphaBeta(alpha0, beta0)
                robot.setDestinationAlphaBeta(alpha0, beta0)
                robot.setXYUniform()  # Scramble unassigned robots.
                invalid.append(robot.id)
            else:
                vrow = valid.row(
                    by_predicate=(polars.col.positioner_id == robot.id),
                    named=True,
                )
                robot.setAlphaBeta(vrow["alpha"], vrow["beta"])
                robot.setDestinationAlphaBeta(alpha0, beta0)

        self.update_coordinates_from_robot_grid(positioner_ids=invalid)

        # The invalid coordinates should now be valid but off target. We mark them as
        # reassigned to keep track of targets that have been moved not because they
        # were collided or for other reason.
        invalid_idx = self.fibre_data["positioner_id"].is_in(invalid).arg_true()
        self.fibre_data[invalid_idx, "reassigned"] = True

        decollided: list[int] = []
        if decollide:
            priority_order = valid["positioner_id"].to_list()

            self.robot_grid, decollided = await decollide_in_executor(
                self.robot_grid,
                simple=simple_decollision,
                priority_order=priority_order,
            )

            if len(decollided) > 0:
                self.log(
                    f"{len(decollided)} positioners were collided and "
                    f"have been reassigned: {decollided}.",
                    level=logging.WARNING,
                    to_command=False,
                )

                self.update_coordinates_from_robot_grid(
                    positioner_ids=decollided,
                    mark_decollided=True,
                )

            # Final check for collisions.
            if len(self.robot_grid.getCollidedRobotList()) > 0:
                raise TrajectoryError("The robot grid remains collided.")

        self._save_grid_dump()

        # Fix deadlocks (this sets the trajectories in the instance).
        self.log("Generating path pair.")
        n_retries = n_deadlock_retries if resolve_deadlocks else -1
        unlocked = await self._resolve_deadlocks(
            n_retries=n_retries,
            path_generation_mode=path_generation_mode,
            force=force,
        )

        if len(unlocked) > 0:
            self.update_coordinates_from_robot_grid(
                positioner_ids=unlocked,
                mark_decollided=True,
            )

        # Mark decollided (and unlocked) positioner_ids. First we get the
        # indices of those rows.
        self._decollided = list(set(decollided + unlocked))
        idx = self.fibre_data["positioner_id"].is_in(self._decollided).arg_true()

        # Now modify the frame in place.
        self.fibre_data[idx, "decollided"] = True
        self.fibre_data[idx, "reassigned"] = True  # All decollided have been reassigned

        if self.from_destination is None:
            raise TrajectoryError("Cannot find valid trajectory.")

        return self.from_destination

    def _save_grid_dump(self):
        """Saves the robot grid to disk.

        Called before trying to generate paths, mostly for debugging if something fails.

        """

        now = Time.now()
        grid_dump = dump_robot_grid(self.robot_grid)
        grid_dump_path = os.path.join(
            config["fps"]["robot_grid_dumps"],
            str(get_sjd(self.assignment.observatory.upper())),
            f"grid_dump_{now.isot}.json",
        )

        try:
            os.makedirs(os.path.dirname(grid_dump_path), exist_ok=True)
            with open(grid_dump_path, "w") as fd:
                json.dump(grid_dump, fd)
        except Exception as ee:
            self.log(f"Error saving grid dump: {ee}", level=logging.ERROR)

    async def _resolve_deadlocks(
        self,
        n_retries: int = 5,
        path_generation_mode: str | None = None,
        force: bool = False,
    ) -> list[int]:
        """Iteratively fix deadlocks."""

        # Save the grid data in case we need to decollide.
        grid_data = dump_robot_grid(self.robot_grid)

        attempt: int = 0
        decollided: list[int] = []

        speed = get_trajectory_speed()

        while True:
            result = await get_path_pair_in_executor(
                self.robot_grid,
                path_generation_mode=path_generation_mode,
                speed=speed,
            )
            self.to_destination, self.from_destination, did_fail, deadlocks = result
            self.trajectory_speed = speed

            n_deadlocks = len(deadlocks)

            if did_fail:
                attempt += 1

                if n_retries < 0:
                    # n_retries == -1 means we don't want to solve for deadlocks. Fail!
                    raise TrajectoryError(
                        "Failed generating a valid trajectory. "
                        f"{n_deadlocks} deadlocks were found."
                    )

                if attempt > n_retries:
                    msg = (
                        f"Attempt {attempt}: {n_deadlocks} deadlocks remain but "
                        "the number of retries has been exhausted."
                    )

                    if force is False:
                        raise TrajectoryError(msg)

                    # With force=True, return the deadlocked trajectory.
                    self.log(msg, level=logging.WARNING, to_command=False)
                    break

                # Replace one of the deadlocked robots with a random new position.
                # TODO: maybe not call setXYUniform and do a small offset.

                if attempt == 1:
                    self.log("Deadlocks found. Attempting resolution.")

                self.log(f"Attempt {attempt}: {n_deadlocks} deadlocks found.")

                to_move = numpy.random.choice(deadlocks)
                self.log(f"Trying to unlock positioner {to_move}.", level=logging.DEBUG)

                # Restore robot grid (it has been mangled by calling get_path_pair).
                self.robot_grid = load_robot_grid(grid_data)

                # Assign new position to the random deadlocked robot.
                self.robot_grid.robotDict[to_move].setXYUniform()

                # Now check if it's collided and decollide it.
                is_online = self.robot_grid.robotDict[to_move].isOffline is False
                if self.robot_grid.isCollided(to_move) and is_online:
                    self.robot_grid.decollideRobot(to_move)
                    if self.robot_grid.isCollided(to_move):
                        raise TrajectoryError("Cannot decollide deadlocked robot.")

                if to_move not in decollided:
                    decollided.append(to_move)

                grid_data = dump_robot_grid(self.robot_grid)

            else:
                if attempt > 1:
                    self.log("All deadlocks have been fixed.")
                break

        return decollided

    def update_coordinates_from_robot_grid(
        self,
        positioner_ids: list[int] | None = None,
        mark_off_target: bool = True,
        mark_decollided: bool = False,
    ):
        """Updates the coordinates of robots from a robot grid.

        This method is expected to be called after `.get_paths` has been called
        and the robot grid has been updated. It updates the ``[xyz]wok_kaiju``
        columns for all the positioners. Additionally, updates the alpha and
        beta values and upstream coordinates for the positioners in
        ``positioner_ids`` (or all the positioners is ``positioner_ids=None``).

        If ``mark_off_target=True``, sets the ``on_target`` column to ``False``
        for the list of ``positioner_ids``.

        If ``mark_decollided=True``, sets the ``decollided`` column to ``True``
        for the list of ``positioner_ids``.

        """

        if positioner_ids is None:
            positioner_ids = self.fibre_data["positioner_id"].unique().to_list()

        n_positioners = len(positioner_ids)
        if n_positioners > 0:
            self.log(f"Recomputing {n_positioners} coordinates.", level=logging.DEBUG)

        new_alpha_beta: NewPositionsType = {}

        # Update the [xyz]wok_kaiju columns with the values the kaiju uses.
        # These should (!) be identical to [xyz]wok. We do this for all the
        # positioners in the grid.
        for robot in self.robot_grid.robotDict.values():
            for fibre_type in ["APOGEE", "BOSS", "Metrology"]:
                if fibre_type == "APOGEE":
                    kaiju_wok = robot.apWokXYZ
                elif fibre_type == "BOSS":
                    kaiju_wok = robot.bossWokXYZ
                elif fibre_type == "Metrology":
                    kaiju_wok = robot.metWokXYZ
                else:
                    raise ValueError(f"Invalid fibre type {fibre_type}.")

                idx = (
                    (self.fibre_data["positioner_id"] == robot.id)
                    & (self.fibre_data["fibre_type"] == fibre_type)
                ).arg_true()

                for icol, col in enumerate(["xwok_kaiju", "ywok_kaiju", "zwok_kaiju"]):
                    self.fibre_data[idx, col] = kaiju_wok[icol]

            # If the robot is in the list it means now it's at a different position
            # now, so we need to update its coordinates in the table. For now we just
            # create a dictionary with the new positions.
            if robot.id in positioner_ids:
                new_alpha_beta[robot.id] = {"alpha": robot.alpha, "beta": robot.beta}

        if len(new_alpha_beta) > 0:
            self.assignment.update_positioner_coordinates(new_alpha_beta)

        idx = self.fibre_data["positioner_id"].is_in(positioner_ids).arg_true()
        if mark_off_target:
            self.fibre_data[idx, "on_target"] = False
        if mark_decollided:
            # Note that this marks all 3 fibres for each robot.
            self.fibre_data[idx, "decollided"] = True

    async def save_snapshot(self, highlight=None):
        """Saves a snapshot of the current robot grid."""

        if self.assignment and self.assignment.observatory:
            observatory = self.assignment.observatory.upper()
        else:
            observatory = None

        mjd = get_sjd(observatory)
        dirpath = os.path.join(config["fps"]["configuration_snapshot_path"], str(mjd))
        if not os.path.exists(dirpath):
            os.makedirs(dirpath)

        cid = self.configuration_id or -999

        path = os.path.join(dirpath, f"configuration_snapshot_{mjd}_{cid}.pdf")

        data = dump_robot_grid(self.robot_grid)

        title = None
        if self.configuration_id:
            title = f"Configuration {self.configuration_id}"

        await run_in_executor(
            get_snapshot_async,
            path,
            data=data,
            highlight=highlight or self._decollided,
            title=title,
            executor="process",
        )

        return path

    @property
    def ingested(self):
        """Returns `True` if the configuration has been loaded to opsdb."""

        if self.configuration_id is None:
            return False

        if connect_database(opsdb.database) is False:
            raise RuntimeError("Cannot connect to database.")

        return (
            opsdb.Configuration.select()
            .where(opsdb.Configuration.configuration_id == self.configuration_id)
            .exists()
        )

    def write_to_database(self, replace=False):
        """Writes the configuration to the database."""

        if connect_database(targetdb.database) is False:
            raise RuntimeError("Cannot connect to database.")

        # Changing the user reconnects to the database, which is not possible inside a
        # transaction. When replacing, this method calls itself in a transaction, but
        # the user has already been changed by then.
        database = targetdb.database
        if "admin" in database._config and not database.in_transaction():
            database.become_admin()

        assert self.assignment.site.time
        epoch = self.assignment.site.time.jd

        if self.configuration_id is None:
            with opsdb.database.atomic():
                if self.design is None:
                    if (
                        targetdb.Design()
                        .select()
                        .where(targetdb.Design.design_id == self.design_id)
                        .exists()
                    ):
                        design_id = self.design_id
                    else:
                        design_id = None
                else:
                    design_id = self.design.design_id

                configuration = opsdb.Configuration(
                    design_id=design_id,
                    epoch=epoch,
                    calibration_version=calibration.fps_calibs_version,
                )
                configuration.save()

            if configuration.configuration_id is None:
                raise JaegerError("Failed loading configuration.")

            self.configuration_id = configuration.configuration_id

        else:
            if self.configuration_id is None:
                raise JaegerError("Must have a configuration_id to replace.")

            if not self.ingested:
                raise JaegerError(
                    f"Configuration ID {self.configuration_id} does not exists "
                    "in opsdb and cannot be replaced."
                )

            if replace is False:
                raise JaegerError(
                    f"Configuration ID {self.configuration_id} has already "
                    "been loaded. Use replace=True to overwrite it."
                )

            with opsdb.database.atomic():
                opsdb.AssignmentToFocal.delete().where(
                    opsdb.AssignmentToFocal.configuration_id == self.configuration_id  # ty: ignore[missing-attribute]
                ).execute(opsdb.database)

                configuration = opsdb.Configuration.get_by_id(self.configuration_id)
                configuration.delete_instance()
                self.configuration_id = None

                return self.write_to_database(replace=False)

        a_data = self.fibre_data.clone()
        a_data = a_data.with_columns(cs.ends_with("focal").fill_nan(None))

        target_data_hole = self.design.get_target_data_dict() if self.design else None

        focals = []
        for row in a_data.iter_rows(named=True):
            pid = row["positioner_id"]
            hole_id = row["hole_id"]
            assigned = row["assigned"]

            if row["valid"]:
                xfocal = row["xfocal"]
                yfocal = row["yfocal"]
            else:
                xfocal = yfocal = None

            if target_data_hole and hole_id in target_data_hole and assigned:
                assignment_pk = target_data_hole[hole_id]["assignment_pk"]
            else:
                assignment_pk = None

            focals.append(
                {
                    "assignment_pk": assignment_pk,
                    "xfocal": xfocal,
                    "yfocal": yfocal,
                    "positioner_id": pid,
                    "fiber_type": row["fibre_type"].lower(),
                    "configuration_id": self.configuration_id,
                    "catalogid": row["catalogid"],
                    "assigned": assigned,
                    "replaced": row["too"],
                }
            )

        with opsdb.database.atomic():
            opsdb.AssignmentToFocal.insert_many(focals).execute(opsdb.database)

    @staticmethod
    def _get_summary_file_path(
        configuration_id: int,
        observatory: str,
        flavour: str,
        legacy: bool = False,
    ):
        """Returns the path for a configuration file in ``SDSSCORE_DIR``."""

        if configuration_id is None:
            raise JaegerError("Configuration ID not set.")

        if "SDSSCORE_DIR" not in os.environ:
            raise JaegerError("$SDSSCORE_DIR is not set. Cannot write summary file.")

        sdsscore_dir = os.environ["SDSSCORE_DIR"]
        sdsscore_legacy_dir = os.environ.get("SDSSCORE_LEGACY_DIR", "")
        path = os.path.join(
            sdsscore_dir if legacy is False else sdsscore_legacy_dir,
            observatory.lower(),
            "summary_files",
            f"{int(configuration_id / 1000):03d}XXX" if not legacy else "",
            f"{int(configuration_id / 100):04d}XX",
            f"confSummary{flavour}-{configuration_id}.par",
        )

        return path

    def get_summary_data(
        self,
        headers: dict | None = None,
        fibre_data: polars.DataFrame | None = None,
    ) -> tuple[dict, Table]:
        """Returns the header and ``FIBERMAP`` table for the ``confSummary`` files.

        Parameters
        ----------
        headers
            A dictionary of header keyword-values that override the default ones.
        fibre_data
            The fibre data to use. If `None`, uses the configuration fibre data.

        Returns
        -------
        summary_data
            A tuple with the header dictionary and the ``FIBERMAP`` table,
            sorted by positioner ID and fibre type.

        """

        # TODO: some time may be saved by doing a single DB query and retrieving
        # all the info at once for all the assignments. Need to be careful
        # to maintain the order.

        if headers is None:
            headers = {}
        if self.configuration_id is None:
            raise JaegerError("Configuration needs to be set and loaded to the DB.")

        adata = self.assignment

        fdata = fibre_data if fibre_data is not None else self.fibre_data.clone()
        fdata = fdata.with_columns(cs.numeric().fill_null(-999).fill_nan(-999))

        design = self.design
        target_data_hole = design.get_target_data_dict() if design else None

        header = {
            "configuration_id": self.configuration_id,
            "robostrategy_run": "NA",
            "fps_calibrations_version": calibration.fps_calibs_version,
            "jaeger_version": jaeger_version,
            "coordio_version": coordio_version,
            "kaiju_version": kaiju_version,
            "design_id": self.design_id,
            "field_id": -999,
            "focal_scale": adata.scale or 0.999882,
            "instruments": "BOSS APOGEE",
            "epoch": adata.site.time.jd if adata.site.time else -999,
            "obstime": Time.now().strftime("%a %b %d %H:%M:%S %Y"),
            "MJD": get_sjd(adata.observatory.upper()),
            "observatory": adata.observatory,
            "temperature": -999.0,
            "raCen": -999.0,
            "decCen": -999.0,
            "pa": -999.0,
            "is_dithered": 0,
            "parent_configuration": -999,
            "dither_radius": -999.0,
            "cloned_from": -999,
        }

        if design:
            header.update(
                {
                    "robostrategy_run": design.field.rs_run,
                    "field_id": design.field.field_id,
                    "raCen": design.field.racen,
                    "decCen": design.field.deccen,
                    "pa": design.field.position_angle,
                }
            )

        header.update(headers)
        header.update(self.extra_summary_data)

        fibermap, default = get_fibermap_table(len(fdata))

        for ii, row_data in enumerate(fdata.iter_rows(named=True)):
            pid = row_data["positioner_id"]
            fibre_type = row_data["fibre_type"]

            hole_id = row_data["hole_id"]

            # Start with the default row.
            row = default.copy()

            if fibre_type.upper() == "APOGEE":
                spec_id = 2
            elif fibre_type.upper() == "BOSS":
                spec_id = 1
            else:
                spec_id = -1

            # Update data that is valid for all fibres.
            row.update(
                {
                    "positionerId": pid,
                    "holeId": hole_id,
                    "fiberType": fibre_type.upper(),
                    "assigned": int(row_data["assigned"]),
                    "decollided": int(row_data["decollided"]),
                    "valid": int(row_data["valid"]),
                    "too": int(row_data["too"]),
                    "on_target": int(row_data["on_target"]),
                    "disabled": int(row_data["disabled"] or row_data["offline"]),
                    "xwok": row_data["xwok"],
                    "ywok": row_data["ywok"],
                    "zwok": row_data["zwok"],
                    "xFocal": row_data["xfocal"],
                    "yFocal": row_data["yfocal"],
                    "alpha": row_data["alpha"],
                    "beta": row_data["beta"],
                    "ra": row_data["ra_epoch"],
                    "dec": row_data["dec_epoch"],
                    "ra_observed": row_data["ra_observed"],
                    "dec_observed": row_data["dec_observed"],
                    "alt_observed": row_data["alt_observed"],
                    "az_observed": row_data["az_observed"],
                    "spectrographId": spec_id,
                    "fiberId": row_data["fibre_id"],
                    "lambda_eff": row_data["wavelength"],
                }
            )

            # And now only the one that is associated with a target.
            if row_data["assigned"] and target_data_hole:
                target = target_data_hole[hole_id]
                row.update(
                    {
                        "racat": target["ra"],
                        "deccat": target["dec"],
                        # Do not use "or" here since zero is a valid value.
                        "pmra": _value_or_missing(target["pmra"]),
                        "pmdec": _value_or_missing(target["pmdec"]),
                        "parallax": _value_or_missing(target["parallax"]),
                        "coord_epoch": target["epoch"] or -999.0,
                        "lambda_design": target["lambda_eff"] or -999.0,
                        "catalogid": target["catalogid"] or -999.0,
                        "carton_to_target_pk": target["carton_to_target_pk"] or -999.0,
                        "cadence": target["cadence"] or "",
                        "firstcarton": target["carton"] or "",
                        "program": target["program"] or "",
                        "category": target["category"] or "",
                        "too_id": target["too_id"] or -999,
                        "too_program": target["too_program"] or "",
                        "delta_ra": target["delta_ra"] or 0.0,
                        "delta_dec": target["delta_dec"] or 0.0,
                    }
                )

                optical_mag = [target[m] or -999.0 for m in ["g", "r", "i", "z"]]
                optical_mag = [-999.0] + optical_mag  # u band
                row.update(
                    {
                        "mag": optical_mag,
                        "optical_prov": target["optical_prov"] or "",
                        "bp_mag": target["bp"] or -999.0,
                        "gaia_g_mag": target["gaia_g"] or -999.0,
                        "rp_mag": target["rp"] or -999.0,
                        "h_mag": target["h"] or -999.0,
                    }
                )

            fibermap[ii] = tuple(row.values())

        fibermap = Table(fibermap)
        fibermap.sort(["positionerId", "fiberType"])

        return header, fibermap

    def write_summary(
        self,
        path: str | pathlib.Path | None = None,
        flavour: str = "",
        overwrite: bool = False,
        headers: dict | None = None,
        fibre_data: polars.DataFrame | None = None,
        write_confSummary_legacy: bool = True,
        write_yanny: bool | None = None,
        write_parquet: bool | None = None,
        parquet_path: str | pathlib.Path | None = None,
        use_s3_bucket: bool | None = None,
        assign_skies: bool | None = None,
    ) -> str | None:
        """Writes the ``confSummary`` files.

        Parameters
        ----------
        path
            The path where to write the Yanny ``confSummary`` file. If `None`,
            writes it to the ``$SDSSCORE_DIR`` summary files tree.
        flavour
            The flavour of the summary file, e.g., ``""`` for ``confSummary``
            or ``"F"`` for ``confSummaryF``.
        overwrite
            Whether to overwrite an existing Yanny file.
        headers
            A dictionary of header keyword-values that override the default ones.
        fibre_data
            The fibre data to use. If `None`, uses the configuration fibre data.
        write_confSummary_legacy
            Whether to also copy the Yanny file to ``$SDSSCORE_LEGACY_DIR``.
            Ignored if ``path`` is provided.
        write_yanny
            Whether to write the Yanny file. If `None`, uses the value of
            ``configuration.summary_files.write_yanny`` in the configuration.
        write_parquet
            Whether to write the Parquet file. If `None`, uses
            `.write_summary_parquet` if set, otherwise the value of
            ``configuration.summary_files.write_parquet`` in the configuration.
        parquet_path
            The path where to write the Parquet file. If `None`, the Parquet file
            is written next to the Yanny file with extension ``.parquet``.
        use_s3_bucket
            Whether to copy the Parquet file to the S3 staging directory
            (``configuration.summary_files.s3_staging_dir``), from where a
            separate process uploads it to the S3 bucket. If `None`, uses the
            value of ``configuration.summary_files.use_s3_bucket``. Files are
            never staged if ``path`` or ``parquet_path`` are provided.
        assign_skies
            Whether to assign the sky carton
            (``configuration.summary_files.skies_carton``) to the unassigned APOGEE
            fibres whose positions are valid skies in the skies mask
            (``configuration.summary_files.skies_mask``). If `None`, uses
            `.assign_skies` if set, otherwise the value of
            ``configuration.summary_files.assign_skies``. If the skies are
            assigned, the ``confSummaryS`` (or ``confSummaryFS``) files are created
            in ``$SDSSCORE_DIR`` as links to the summary files, unless ``path`` or
            ``parquet_path`` are provided. If assigning the skies fails, the
            summary files are written without them and the links are not created.

        Returns
        -------
        path
            The path to the Yanny file, or the path to the Parquet file if
            only that one was written. `None` if no file was written.

        """

        header, fibermap = self.get_summary_data(headers=headers, fibre_data=fibre_data)

        # Assign the sky carton before writing so that both the Yanny and
        # Parquet files include it. Failing to assign the skies should not
        # prevent the configuration from being loaded.
        skies_assigned: bool = False
        skies_options = self._get_skies_options(assign_skies)
        if skies_options is not None:
            try:
                n_skies = assign_skies_to_fibermap(fibermap, *skies_options)
            except Exception as err:
                self._log_skies_failed(err)
            else:
                skies_assigned = True
                self._log_skies_assigned(n_skies)

        return self._write_summary_files(
            header,
            fibermap,
            skies_assigned=skies_assigned,
            path=path,
            flavour=flavour,
            overwrite=overwrite,
            write_confSummary_legacy=write_confSummary_legacy,
            write_yanny=write_yanny,
            write_parquet=write_parquet,
            parquet_path=parquet_path,
            use_s3_bucket=use_s3_bucket,
        )

    async def write_summary_async(
        self,
        path: str | pathlib.Path | None = None,
        flavour: str = "",
        overwrite: bool = False,
        headers: dict | None = None,
        fibre_data: polars.DataFrame | None = None,
        write_confSummary_legacy: bool = True,
        write_yanny: bool | None = None,
        write_parquet: bool | None = None,
        parquet_path: str | pathlib.Path | None = None,
        use_s3_bucket: bool | None = None,
        assign_skies: bool | None = None,
    ) -> str | None:
        """Writes the ``confSummary`` files without blocking the event loop.

        Same as `.write_summary`, but the check of the skies mask, which reads
        the mask from disk, runs in an executor. Use this method from coroutines
        that run in the event loop. The parameters are the same as for
        `.write_summary`.

        """

        header, fibermap, skies_assigned = await self.get_summary_data_async(
            headers=headers,
            fibre_data=fibre_data,
            assign_skies=assign_skies,
        )

        return self._write_summary_files(
            header,
            fibermap,
            skies_assigned=skies_assigned,
            path=path,
            flavour=flavour,
            overwrite=overwrite,
            write_confSummary_legacy=write_confSummary_legacy,
            write_yanny=write_yanny,
            write_parquet=write_parquet,
            parquet_path=parquet_path,
            use_s3_bucket=use_s3_bucket,
        )

    def _get_skies_options(self, assign_skies: bool | None) -> tuple[str, str] | None:
        """Returns the skies mask and carton, or `None` if skies are not assigned.

        ``assign_skies`` overrides `.assign_skies`, which overrides the value of
        ``configuration.summary_files.assign_skies``. If the skies should be
        assigned but the mask is not set, logs a warning and returns `None`.

        """

        summary_files_config = get_summary_files_config()

        if assign_skies is None:
            if self.assign_skies is not None:
                assign_skies = self.assign_skies
            else:
                assign_skies = summary_files_config.get("assign_skies", False)

        if not assign_skies:
            return None

        skies_mask = summary_files_config.get("skies_mask", None)
        if not skies_mask:
            self._log_skies_failed(JaegerError("The skies mask is not set."))
            return None

        skies_carton = summary_files_config.get(
            "skies_carton",
            "ops_sky_apogee_best_unassigned",
        )

        return str(skies_mask), str(skies_carton)

    def _log_skies_failed(self, err: Exception):
        """Logs a failure assigning the skies."""

        self.log(
            f"Failed assigning skies to unassigned fibres: {err}",
            level=logging.WARNING,
        )

    def _log_skies_assigned(self, n_skies: int):
        """Logs the number of fibres with an assigned sky."""

        self.log(f"Assigned sky carton to {n_skies} unassigned fibres.")

    def _write_summary_files(
        self,
        header: dict,
        fibermap: Table,
        skies_assigned: bool = False,
        path: str | pathlib.Path | None = None,
        flavour: str = "",
        overwrite: bool = False,
        write_confSummary_legacy: bool = True,
        write_yanny: bool | None = None,
        write_parquet: bool | None = None,
        parquet_path: str | pathlib.Path | None = None,
        use_s3_bucket: bool | None = None,
    ) -> str | None:
        """Writes the Yanny and Parquet ``confSummary`` files.

        See `.write_summary` for the parameters. ``skies_assigned`` indicates
        whether the sky carton was assigned to ``fibermap``, in which case the
        ``confSummary(F)S`` links are created.

        """

        summary_files_config = get_summary_files_config()

        if write_yanny is None:
            write_yanny = summary_files_config.get("write_yanny", True)

        if write_parquet is None:
            if self.write_summary_parquet is not None:
                write_parquet = self.write_summary_parquet
            else:
                write_parquet = summary_files_config.get("write_parquet", True)

        assert self.configuration_id is not None

        custom_path = path is not None

        if path is None:
            path = self._get_summary_file_path(
                self.configuration_id,
                self.assignment.observatory,
                flavour,
            )

        path = os.path.expandvars(os.path.expanduser(str(path)))

        # Only stage files and create the confSummaryS links for files written
        # to the default location in $SDSSCORE_DIR.
        stage_parquet = not custom_path and parquet_path is None
        update_S = not custom_path and parquet_path is None
        link_S = skies_assigned and update_S

        if custom_path:
            write_confSummary_legacy = False  # Do not write test file if path is custom

        if parquet_path is None:
            parquet_path = pathlib.Path(path).with_suffix(".parquet")

        written_path: str | None = None

        if write_yanny:
            self._write_summary_yanny(
                path,
                header,
                fibermap,
                flavour=flavour,
                overwrite=overwrite,
                write_confSummary_legacy=write_confSummary_legacy,
            )
            written_path = path

            if update_S:
                self._update_summary_S_link(path, link_S)

        if write_parquet:
            # Failing to write the Parquet file should not prevent the
            # configuration from being loaded.
            try:
                summary_df = confSummary_to_dataframe(
                    header,
                    fibermap,
                    flavour=flavour,
                )
                write_confSummary_parquet(summary_df, parquet_path)

                written_path = written_path or str(parquet_path)
            except Exception as err:
                warn(f"Failed writing Parquet summary file: {err}")
            else:
                if update_S:
                    self._update_summary_S_link(parquet_path, link_S)

                if stage_parquet:
                    try:
                        stage_confSummary_parquet(
                            parquet_path,
                            self.configuration_id,
                            flavour=flavour,
                            use_s3_bucket=use_s3_bucket,
                        )
                    except Exception as err:
                        warn(f"Failed staging Parquet summary file for S3: {err}")

        return written_path

    def _update_summary_S_link(self, path: str | pathlib.Path, link: bool):
        """Creates or removes the ``confSummary(F)S`` link to a summary file.

        If ``link`` is `False`, removes an existing link (but not a regular file),
        since the summary file it points to no longer has the skies assigned.

        """

        try:
            if link:
                link_confSummaryS(path)
            else:
                path_S = get_confSummaryS_path(path)
                if path_S.is_symlink():
                    path_S.unlink()
        except Exception as err:
            warn(f"Failed updating the S flavour link for {path!s}: {err}")

    async def get_summary_data_async(
        self,
        headers: dict | None = None,
        fibre_data: polars.DataFrame | None = None,
        assign_skies: bool | None = None,
    ) -> tuple[dict, Table, bool]:
        """Returns the data for the ``confSummary`` files, including assigned skies.

        Same as `.get_summary_data`, but also assigns the sky carton to the
        unassigned APOGEE fibres that are valid skies, if enabled. The skies mask
        is read in an executor. See `.write_summary` for the parameters.

        Returns
        -------
        summary_data
            A tuple with the header dictionary, the ``FIBERMAP`` table, and
            whether the skies were assigned.

        """

        header, fibermap = self.get_summary_data(headers=headers, fibre_data=fibre_data)

        skies_assigned: bool = False
        skies_options = self._get_skies_options(assign_skies)
        if skies_options is not None:
            try:
                n_skies = await run_in_executor(
                    assign_skies_to_fibermap,
                    fibermap,
                    *skies_options,
                )
            except Exception as err:
                self._log_skies_failed(err)
            else:
                skies_assigned = True
                self._log_skies_assigned(n_skies)

        return header, fibermap, skies_assigned

    def _write_summary_yanny(
        self,
        path: str,
        header: dict,
        fibermap: Table,
        flavour: str = "",
        overwrite: bool = False,
        write_confSummary_legacy: bool = True,
    ):
        """Writes the Yanny ``confSummary`` file."""

        assert self.configuration_id is not None

        if os.path.exists(path):
            if overwrite:
                warn(f"Summary file {os.path.basename(path)} exists. Overwriting it.")
                os.remove(path)
            else:
                raise JaegerError(f"Summary file {os.path.basename(path)} exists.")

        os.makedirs(os.path.dirname(path), exist_ok=True)

        write_ndarray_to_yanny(
            str(path),
            [fibermap],
            structnames=["FIBERMAP"],
            hdr=header,
            enums={"fiberType": ("FIBERTYPE", ("BOSS", "APOGEE", "METROLOGY", "NONE"))},
        )

        self._summary_file = str(path)

        # This is a test for now, but eventually we'll change to this format of
        # SDSSCORE directories.
        if write_confSummary_legacy and "SDSSCORE_LEGACY_DIR" in os.environ:
            legacy_path = self._get_summary_file_path(
                self.configuration_id,
                self.assignment.observatory,
                flavour,
                legacy=True,
            )
            os.makedirs(os.path.dirname(legacy_path), exist_ok=True)
            shutil.copyfile(path, legacy_path)


class Configuration(BaseConfiguration[Assignment]):
    """A configuration based on a target design."""

    def __init__(
        self,
        design: Design,
        fps: FPS | None = None,
        epoch: float | None = None,
        scale: float | None = None,
        boss_wavelength: float | None = None,
        apogee_wavelength: float | None = None,
    ):
        super().__init__(fps=fps, scale=scale)

        self.design = design
        self.design_id = design.design_id

        log.info("Creating assignment instance.")
        with Timer() as timer:
            self.assignment = Assignment(
                self,
                epoch=epoch,
                scale=scale,
                boss_wavelength=boss_wavelength,
                apogee_wavelength=apogee_wavelength,
            )
        log.debug(f"Assignment instance created in {timer.elapsed:.2f} seconds.")

        assert self.assignment.site.time

        self.epoch = self.assignment.site.time.jd
        self.scale = scale

    def __repr__(self):
        return (
            f"<Configuration (configuration_id={self.configuration_id} "
            f"design_id={self.design_id})>"
        )

    async def get_offset_paths(self) -> bool:
        """Tries to generate a trajectory to the targets without folding the robots.

        This is meant for designs that observe the same targets as the current one but
        swapping the APOGEE and BOSS fibres. In that case the fibres only need to move
        by the distance between them, and the robots can go from their current
        positions to the new targets with a small offset, as in the FVC loop.

        The robots that are not assigned stay at their current positions. An assigned
        robot is also held at its current position, and will not be on target, if

        - its APOGEE or BOSS fibres would move more than the distance between them, plus
          ``distance_tolerance`` (in mm),
        - any of its arms would move more than ``max_angle`` degrees. This happens when
          the target is at the other side of the limit of the alpha arm,
        - or it would collide at the new position.

        The targets lost to collisions would also be lost in a normal configuration, but
        not those that require a large move. If the fraction of the latter is larger than
        ``max_large_move_fraction``, or if it is not possible to generate the
        trajectories, the configuration is not modified and `.get_paths` must be used
        instead. Robots that were already off target for the same target in the current
        configuration do not count towards that fraction. The parameters are defined in
        ``configuration.offset_trajectory``.

        In addition to `.offset_trajectory`, this method sets the trajectories between
        the targets and the folded position, as `.get_paths` does, which are needed to
        fold the robots after observing the configuration.

        Returns
        -------
        result
            `True` if the offset trajectory has been generated.

        """

        fibre_data = self.fibre_data.clone()

        try:
            if await self._get_offset_paths():
                return True
        except (JaegerError, RuntimeError) as err:  # kaiju raises RuntimeError.
            self.log(
                f"Cannot use an offset trajectory: {err}",
                level=logging.WARNING,
            )

        self.fibre_data = fibre_data
        self.to_destination = self.from_destination = self.offset_trajectory = None
        self._decollided = []

        return False

    def _get_already_off_target(self, fps: FPS) -> set[int]:
        """Returns the robots that are off target in the current FPS configuration.

        Only includes robots that are assigned to the same target in this configuration.

        """

        current = fps.configuration

        # In dithered configurations all the robots are marked as off target.
        if current is None or current.is_dither or not current.executed:
            return set()

        def get_targets(data: polars.DataFrame) -> set[tuple[int, int]]:
            data = data.filter(polars.col.assigned, polars.col.catalogid.is_not_null())
            return set(data[["positioner_id", "catalogid"]].iter_rows())

        off_target = current.fibre_data.filter(~polars.col.on_target)

        return {
            pid for pid, _ in get_targets(off_target) & get_targets(self.fibre_data)
        }

    async def _get_offset_paths(self) -> bool:
        """Generates the offset trajectory. See `.get_offset_paths`."""

        options = config["configuration"].get("offset_trajectory", {})
        distance_tolerance: float = options.get("distance_tolerance", 0.5)
        max_angle: float = options.get("max_angle", 30.0)
        max_large_move_fraction: float = options.get("max_large_move_fraction", 0.01)

        fps = self.fps or FPS.get_instance()
        assert isinstance(fps, FPS), "FPS instance not initialised."

        await fps.update_position()
        positions = fps.get_positions_dict()

        self.robot_grid = self._initialise_grid()
        robots = {
            robot.id: robot
            for robot in self.robot_grid.robotDict.values()
            if not robot.isOffline
        }
        offline = [pid for pid in self.robot_grid.robotDict if pid not in robots]

        current: dict[int, tuple[float, float]] = {}
        for pid in robots:
            alpha, beta = positions.get(pid, (None, None))
            if alpha is None or beta is None:
                raise JaegerError(f"The position of positioner {pid} is unknown.")
            current[pid] = (alpha, beta)

        # Same tolerance as FPS.is_folded(), which fails if a position is unknown.
        lattice = config["kaiju"]["lattice_position"]
        if numpy.allclose([*current.values()], lattice, rtol=0, atol=1):
            self.log(
                "Not using an offset trajectory. The robots are folded.",
                level=logging.DEBUG,
            )
            return False

        valid = self.fibre_data.filter(polars.col.assigned & polars.col.valid)
        targets: dict[int, tuple[float, float]] = {
            pid: (alpha, beta)
            for pid, alpha, beta in valid[
                ["positioner_id", "alpha", "beta"]
            ].iter_rows()
            if pid in robots
        }

        held: set[int] = set()

        # Move the robots in the grid to the new positions if the move is small.
        for pid, robot in robots.items():
            robot.setAlphaBeta(*current[pid])
            if pid not in targets:
                continue

            old_apogee = numpy.array(robot.apWokXYZ)
            old_boss = numpy.array(robot.bossWokXYZ)

            robot.setAlphaBeta(*targets[pid])

            distance = max(
                numpy.linalg.norm(numpy.array(robot.apWokXYZ) - old_apogee),
                numpy.linalg.norm(numpy.array(robot.bossWokXYZ) - old_boss),
            )
            max_distance = numpy.linalg.norm(old_apogee - old_boss) + distance_tolerance
            angle = numpy.abs(numpy.subtract(targets[pid], current[pid])).max()

            if distance > max_distance or angle > max_angle:
                robot.setAlphaBeta(*current[pid])
                held.add(pid)

        # Do not count the robots that were already off target. Note that if there are no
        # targets, or none can be reached, this is not an offset.
        n_large = len(held)
        n_lost = len(held - self._get_already_off_target(fps))
        max_lost = max_large_move_fraction * len(targets)
        if n_large == len(targets) or n_lost > max_lost:
            # This is the case for most designs.
            self.log(
                "Not using an offset trajectory. "
                f"{n_large} of {len(targets)} robots require a large move "
                f"({n_large - n_lost} were already off target).",
                level=logging.DEBUG,
            )
            return False

        # Hold the robots that would collide. First try to hold only one of the robots in
        # each collision. If that is not enough hold all the collided robots. Holding a
        # robot can cause a collision with a neighbour, so repeat until there are none.
        while collided := self.robot_grid.getCollidedRobotList():
            moving = [pid for pid in collided if pid in targets and pid not in held]
            if len(moving) == 0:
                raise TrajectoryError(f"Robots {sorted(collided)} are collided.")

            n_held = len(held)
            for pid in moving:
                if not self.robot_grid.isCollided(pid):
                    continue
                robots[pid].setAlphaBeta(*current[pid])
                if self.robot_grid.isCollided(pid):
                    robots[pid].setAlphaBeta(*targets[pid])
                else:
                    held.add(pid)

            if len(held) == n_held:
                for pid in moving:
                    robots[pid].setAlphaBeta(*current[pid])
                held.update(moving)

        # Update the coordinates of the robots that are not at their targets.
        self.fibre_data = self.fibre_data.with_columns(
            offline=polars.col.offline | polars.col.positioner_id.is_in(offline)
        )

        not_on_target = [
            pid
            for pid in self.robot_grid.robotDict
            if pid not in targets or pid in held
        ]
        self.update_coordinates_from_robot_grid(positioner_ids=not_on_target)

        self._decollided = sorted(held)
        self.fibre_data = self.fibre_data.with_columns(
            reassigned=polars.col.reassigned
            | polars.col.positioner_id.is_in(not_on_target),
            decollided=polars.col.decollided
            | polars.col.positioner_id.is_in(self._decollided),
        )

        # Trajectories between the new positions and the folded position. Do not solve
        # deadlocks since that moves the robots to random positions.
        self._save_grid_dump()
        new = {pid: (robot.alpha, robot.beta) for pid, robot in robots.items()}
        await self._resolve_deadlocks(n_retries=-1)

        # And now the trajectory from the current to the new positions. The current
        # positions may be slightly collided after the FVC loop.
        offset_grid = get_robot_grid(fps)
        for pid in robots:
            offset_grid.robotDict[pid].setAlphaBeta(*current[pid])
            offset_grid.robotDict[pid].setDestinationAlphaBeta(*new[pid])

        trajectory, _, did_fail, deadlocks = await get_path_pair_in_executor(
            offset_grid,
            path_generation_mode="greedy",
            stop_if_deadlock=True,
            ignore_initial_collisions=True,
            speed=self.trajectory_speed,
        )
        if did_fail or trajectory is None:
            raise TrajectoryError(
                f"{len(deadlocks)} deadlocks were found in the offset trajectory."
            )

        self.offset_trajectory = trajectory

        if len(held) > 0:
            self.log(
                f"{len(held)} positioners will not be moved to their targets "
                f"({n_large} require a large move and {len(held) - n_large} would "
                f"collide): {self._decollided}.",
                level=logging.WARNING,
            )

        return True


class DitheredConfiguration(BaseConfiguration[Assignment]):
    """A positioner configuration dithered from a parent configuration."""

    def __init__(
        self,
        parent: BaseConfiguration,
        radius: float,
        fps: FPS | None = None,
        epoch: float | None = None,
    ):
        assert parent.design

        super().__init__(fps=fps, scale=parent.scale)

        # This needs to be set after the __init__ beccause __init__ sets parent=None.
        self.parent_configuration = parent
        assert self.parent_configuration.design

        self.is_dither = True

        self.epoch = epoch or self.parent_configuration.epoch

        self.design = self.parent_configuration.design
        self.design_id = self.design.design_id

        self.assignment = Assignment(
            self,
            epoch=epoch or self.parent_configuration.epoch,
            compute_coordinates=False,
            scale=self.scale,
        )

        self.assignment.fibre_data = parent.assignment.fibre_data.clone()
        self.assignment.site.set_time(parent.epoch)

        icrs_bore = ICRS([[self.design.field.racen, self.design.field.deccen]])
        self.assignment.boresight = Observed(
            icrs_bore,
            site=self.assignment.site,
            wavelength=INST_TO_WAVE["GFA"],
        )

        self.radius = radius

        self.extra_summary_data = {
            "parent_configuration": parent.configuration_id or -999,
            "is_dithered": 1,
            "dither_radius": radius,
        }

    async def get_paths(self, collision_buffer: float | None = None):  # ty: ignore[incompatible-method-override]
        """Get trajectory paths."""

        self.robot_grid = self._initialise_grid(collision_buffer=collision_buffer)

        fps = self.fps or FPS.get_instance()
        assert isinstance(fps, FPS), "FPS instance not initialised."

        await fps.update_position()
        positions = fps.get_positions_dict()

        for robot in self.robot_grid.robotDict.values():
            if robot.isOffline:
                continue

            robot.setAlphaBeta(*positions[robot.id])
            new_alpha, new_beta = robot.uniformDither(self.radius)
            robot.setDestinationAlphaBeta(new_alpha, new_beta)

        speed = get_trajectory_speed()

        (
            self.to_destination,
            self.from_destination,
            *_,
        ) = await get_path_pair_in_executor(
            self.robot_grid,
            path_generation_mode="greedy",
            ignore_did_fail=True,
            stop_if_deadlock=True,
            ignore_initial_collisions=True,
            speed=speed,
        )
        self.trajectory_speed = speed

        if self.to_destination is None or self.from_destination is None:
            raise ValueError("Failed generating to and from destination paths.")

        # Get the actual last points where we went. Due to deadlocks and
        # collisions these may not actually be the ones we set.
        new_positions: dict[int, dict[Literal["alpha", "beta"], float | None]] = {}
        for positioner_id in self.robot_grid.robotDict:
            if positioner_id in self.to_destination:
                alpha = self.to_destination[positioner_id]["alpha"][-1][0]
                beta = self.to_destination[positioner_id]["beta"][-1][0]
            else:
                alpha, beta = positions[positioner_id]

            new_positions[positioner_id] = {"alpha": alpha, "beta": beta}

        # Recompute coordinates for the new positions.
        self.assignment.update_positioner_coordinates(
            new_positions,
            validate=False,
        )

        # Unset all the measured and kaiju work coordinates.
        wok_ax: dict[str, polars.Expr] = {}
        for ax in ["x", "y", "z"]:
            wok_ax[f"{ax}wok_measured"] = polars.lit(None, dtype=polars.Float64)
            wok_ax[f"{ax}wok_kaiju"] = polars.lit(None, dtype=polars.Float64)

        self.fibre_data = self.fibre_data.with_columns(
            on_target=False,
            valid=True,
            **wok_ax,
        )

        self.assignment.validate()

        return self.to_destination


class ManualConfiguration(BaseConfiguration[ManualAssignment]):
    """A configuration create manually.

    Parameters
    ----------
    positions
        A dictionary containing the targeting information. It must be a
        mapping of hole ID to a tuple of ``alpha`` and ``beta`` positions.
    observatory
        The observatory name. If `None`, uses the value from the configuration.
    fps
        The FPS instance to use. If `None`, uses the currently running instance.
    field_centre
        A tuple or array with the boresight coordinates as current epoch
        RA/Dec. If `None`, target coordinates must be positioner or wok.
    design_id
        A design identifier for this configuration.
    position_angle
        The position angle of the field.

    """

    assignment: ManualAssignment

    def __init__(
        self,
        positions: dict[int, tuple[float | None, float | None]],
        observatory,
        fps: FPS | None = None,
        field_centre: tuple[float, float] | numpy.ndarray | None = None,
        design_id: int = -999,
        position_angle: float = 0.0,
        scale: float | None = None,
    ):
        super().__init__(fps=fps, scale=scale)

        self.design = None
        self.design_id = design_id
        self.epoch = None

        self.assignment = ManualAssignment(
            self,
            positions,
            observatory,
            field_centre=field_centre,
            position_angle=position_angle,
            scale=scale,
        )

    @classmethod
    def create_from_positions(
        cls,
        observatory: str,
        positions: dict[int, tuple[float | None, float | None]],
        **kwargs,
    ):
        """Create a manual configuration from robot positions.

        Parameters
        ----------
        observatory
            The observatory for whose FPS these positions are meant.
        positions
            A dictionary of positioner ID to a tuple of ``(alpha, beta)``.

        """

        wok_data = get_wok_data(observatory)

        for row in wok_data.iter_rows(named=True):
            positioner_id = row["positionerID"]

            if positioner_id not in positions:
                raise ValueError(f"Values for positioner {positioner_id} not provided.")

        return cls(positions, observatory, **kwargs)
