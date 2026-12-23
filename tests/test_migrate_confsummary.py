#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# @Author: José Sánchez-Gallego (gallegoj@uw.edu)
# @Date: 2026-12-23
# @Filename: test_migrate_confsummary.py
# @License: BSD 3-clause (http://www.opensource.org/licenses/BSD-3-Clause)

from __future__ import annotations

import importlib.util
import os
import pathlib
import re
import shutil
import subprocess
import sys

import polars
import pyarrow.parquet
import pytest
from click.testing import CliRunner
from polars.testing import assert_frame_equal

from jaeger.target.schemas import (
    CONFSUMMARY_HEADER_SCHEMA,
    CONFSUMMARY_PARQUET_SCHEMA,
)
from jaeger.target.tools import (
    _read_confSummary_raw,
    confSummary_to_dataframe,
    write_confSummary_parquet,
)


ROOT = pathlib.Path(__file__).parents[1]
SCRIPT = ROOT / "scripts/migrate_confsummary_parquet.py"
TEST_CONFSUMMARY = ROOT / "tests/data/confSummary-test.par"

spec = importlib.util.spec_from_file_location("migrate_confsummary_parquet", SCRIPT)
assert spec is not None and spec.loader is not None
migrate = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = migrate
spec.loader.exec_module(migrate)


# Does the same as sdss-yanny-to-parquet with the options that the script uses.
STUB_TOOL = f"""#!{sys.executable}
import pathlib, sys
import polars
from sdsstools import yanny

output_dir = [arg[13:] for arg in sys.argv if arg.startswith("--output-dir=")][0]
status = 0
for path in sys.stdin.read().splitlines():
    try:
        header = dict(yanny(path))
        data = polars.DataFrame(header.pop("FIBERMAP"))
    except Exception:
        print(f"10:00:00 [ERROR] {{path}}: failed to parse: bad file", file=sys.stderr)
        status = 1
        continue
    data = data.with_columns(polars.selectors.binary().cast(polars.String()))
    data = data.select([polars.lit(v).alias(k) for k, v in header.items()] + [polars.all()])
    data.write_parquet(f"{{output_dir}}/{{pathlib.Path(path).stem}}.parquet")
sys.exit(status)
"""


def _write_yanny(sdsscore: pathlib.Path, name: str = "confSummary-1234.par", **header):
    """Writes a copy of the test file for configuration 1234."""

    data = TEST_CONFSUMMARY.read_text()
    for key, value in {"configuration_id": 1234, **header}.items():
        data, n = re.subn(rf"(?m)^{key} .*$", f"{key} {value}", data)
        assert n == 1

    # Parsing Yanny files is slow. Keep only some of the rows.
    lines = data.splitlines(keepends=True)
    rows = [line for line in lines if line.startswith("FIBERMAP ")]
    data = "".join(line for line in lines if line not in rows[60:])

    path = sdsscore / "apo/summary_files/001XXX/0012XX" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data)

    return path


def _write_old_parquet(yanny_path: pathlib.Path, name: str, **header):
    """Writes a Parquet file with placeholders and without the new columns."""

    raw_header, fibermap = _read_confSummary_raw(yanny_path)
    raw_header.update(header)

    data = polars.DataFrame(fibermap).with_columns(
        polars.selectors.binary().cast(polars.String())
    )
    data = data.with_columns(
        polars.lit(value).cast(CONFSUMMARY_HEADER_SCHEMA[key]).alias(key)
        for key, value in raw_header.items()
    )

    path = yanny_path.with_name(name)
    data.write_parquet(path)

    return path


def _run(sdsscore: pathlib.Path, output: pathlib.Path, *args: str):
    if "--yanny-tool" not in args:
        args = (*args, "--yanny-tool", str(sdsscore.with_name("stub")))

    return CliRunner().invoke(
        migrate.migrate_confsummary_parquet,
        [str(sdsscore), str(output), *args],
    )


@pytest.fixture()
def dirs(tmp_path: pathlib.Path):
    # Use a stub so that the tests do not depend on the tool being installed.
    stub = tmp_path / "stub"
    stub.write_text(STUB_TOOL)
    stub.chmod(0o755)

    return tmp_path / "sdsscore", tmp_path / "output"


def _output(output: pathlib.Path, flavour: str = "") -> pathlib.Path:
    directory = output / "summary_files/apo/001XXX/0012XX"
    return directory / f"confSummary{flavour}-1234.parquet"


@pytest.mark.parametrize("flavour", ["", "F"])
def test_migrate_yanny(dirs: tuple[pathlib.Path, pathlib.Path], flavour: str):
    path = _write_yanny(dirs[0], f"confSummary{flavour}-1234.par")

    result = _run(*dirs)
    assert result.exit_code == 0, result.output
    assert "1 from Yanny" in result.output
    assert "[APO] 1/1 (100.0%), 0 failed" in result.output

    data = polars.read_parquet(_output(dirs[1], flavour))
    assert data.schema == CONFSUMMARY_PARQUET_SCHEMA

    expected = confSummary_to_dataframe(*_read_confSummary_raw(path), flavour=flavour)
    assert_frame_equal(data, expected)


def test_migrate_parquet_nulls(dirs: tuple[pathlib.Path, pathlib.Path]):
    """The placeholders in existing Parquet files are replaced with nulls."""

    yanny = _write_yanny(dirs[0])
    path = _write_old_parquet(yanny, "confSummaryS-1234.parquet")
    assert polars.read_parquet(path)["racat"].null_count() == 0

    result = _run(*dirs)
    assert result.exit_code == 0, result.output
    assert "1 from Parquet, 1 from Yanny" in result.output

    from_parquet = polars.read_parquet(_output(dirs[1], "S"))
    from_yanny = polars.read_parquet(_output(dirs[1]))

    assert from_parquet["racat"].null_count() > 0
    assert (from_parquet["flavour"] == "S").all()
    assert_frame_equal(from_parquet.drop("flavour"), from_yanny.drop("flavour"))


def test_migrate_prefers_parquet(dirs: tuple[pathlib.Path, pathlib.Path]):
    yanny = _write_yanny(dirs[0])
    _write_old_parquet(yanny, "confSummary-1234.parquet", robostrategy_run="parquet")

    result = _run(*dirs)
    assert "1 from Parquet, 0 from Yanny" in result.output

    data = polars.read_parquet(_output(dirs[1]))
    assert (data["robostrategy_run"] == "parquet").all()


def test_migrate_is_idempotent(dirs: tuple[pathlib.Path, pathlib.Path]):
    _write_yanny(dirs[0])
    _run(*dirs)

    # Use the output as input, with the S flavour as a link, as jaeger does.
    sdsscore = dirs[0].with_name("migrated")
    path = sdsscore / "apo/summary_files/001XXX/0012XX/confSummary-1234.parquet"
    path.parent.mkdir(parents=True)
    path.write_bytes(_output(dirs[1]).read_bytes())
    path.with_name("confSummaryS-1234.parquet").symlink_to(path.name)

    output = dirs[1].with_name("output2")
    result = _run(sdsscore, output)
    assert result.exit_code == 0, result.output

    data = polars.read_parquet(path)
    assert_frame_equal(polars.read_parquet(_output(output)), data)

    data_S = polars.read_parquet(_output(output, "S"))
    assert (data_S["flavour"] == "S").all()
    assert_frame_equal(data_S.drop("flavour"), data.drop("flavour"))


def test_migrate_skip_overwrite_dry_run(dirs: tuple[pathlib.Path, pathlib.Path]):
    _write_yanny(dirs[0])
    _write_yanny(dirs[0], "confSummaryF-1234_nudge.par")

    result = _run(*dirs, "--dry-run", "-v")
    assert "Migrated 1 files" in result.output
    assert " -> " in result.output
    assert "Ignored 1 files" in result.output
    assert not dirs[1].exists()

    assert "Migrated 1 files" in _run(*dirs).output
    assert "Migrated 0 files" in _run(*dirs).output
    assert "Migrated 1 files" in _run(*dirs, "--overwrite").output


def test_migrate_integer_header_as_float(dirs: tuple[pathlib.Path, pathlib.Path]):
    _write_yanny(dirs[0], cloned_from="-999.0", parent_configuration="12.0")

    result = _run(*dirs)
    assert result.exit_code == 0, result.output

    data = polars.read_parquet(_output(dirs[1]))
    assert data["cloned_from"].is_null().all()
    assert (data["parent_configuration"] == 12).all()


def test_clean_header():
    header = {"MJD": "nan", "pa": "", "design_id": "3", "obstime": "", "epoch": 1.5}
    cleaned = migrate.clean_header(header)
    assert cleaned == {**header, "MJD": None, "pa": None, "design_id": 3}

    with pytest.raises(ValueError, match="not an integer"):
        migrate.clean_header({"MJD": "1.5"})


@pytest.mark.parametrize(
    "header,error",
    [
        ({"configuration_id": 1}, "configuration_id is 1"),
        ({"observatory": "LCO"}, "observatory is 'LCO'"),
        ({"MJD": "1\nnew_key 1"}, "not in the current schema: ['new_key']"),
    ],
)
def test_migrate_invalid(
    dirs: tuple[pathlib.Path, pathlib.Path],
    header: dict,
    error: str,
):
    _write_yanny(dirs[0], **header)
    _write_yanny(dirs[0], "confSummaryF-1234.par")

    result = _run(*dirs)
    assert result.exit_code == 1
    assert error in result.output
    assert not _output(dirs[1]).exists()
    assert _output(dirs[1], "F").exists()


@pytest.mark.parametrize(
    "expr,error",
    [
        (polars.lit("F").alias("flavour"), "does not match"),
        (polars.int_range(polars.len()).alias("MJD"), "more than one value"),
    ],
)
def test_migrate_invalid_parquet(
    dirs: tuple[pathlib.Path, pathlib.Path],
    expr: polars.Expr,
    error: str,
):
    path = _write_old_parquet(_write_yanny(dirs[0]), "confSummary-1234.parquet")
    polars.read_parquet(path).with_columns(expr).write_parquet(path)

    result = _run(*dirs)
    assert result.exit_code == 1
    assert error in result.output


def test_migrate_output_inside_sdsscore(tmp_path: pathlib.Path):
    result = _run(tmp_path, tmp_path / "output", "--yanny-tool", str(sys.executable))
    assert result.exit_code == 2
    assert "cannot be inside" in result.output


def test_migrate_jobs_no_calibrations_warning(
    dirs: tuple[pathlib.Path, pathlib.Path],
):
    """Runs the script with several processes and without ``$WOKCALIB_DIR``."""

    _write_yanny(dirs[0])
    _write_yanny(dirs[0], "confSummaryF-1234.par")

    env = {k: v for k, v in os.environ.items() if k != "WOKCALIB_DIR"}
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(dirs[0]), str(dirs[1]), "--jobs", "2"]
        + ["--yanny-tool", str(dirs[0].with_name("stub"))],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    assert "2 from Yanny" in result.stdout
    assert "calibration" not in (result.stdout + result.stderr).lower()
    assert _output(dirs[1]).exists() and _output(dirs[1], "F").exists()


def test_migrate_file_format(dirs: tuple[pathlib.Path, pathlib.Path]):
    """The files are smaller but have the same Arrow schema as those from jaeger."""

    path = _write_yanny(dirs[0])
    _run(*dirs)

    data = confSummary_to_dataframe(*_read_confSummary_raw(path))
    reference = write_confSummary_parquet(data, dirs[1] / "reference.parquet")
    output = _output(dirs[1])

    schema = pyarrow.parquet.read_schema(output)
    assert schema.equals(pyarrow.parquet.read_schema(reference))
    assert output.stat().st_size < reference.stat().st_size
    assert list(output.parent.iterdir()) == [output]

    # All the columns with special settings exist (pyarrow ignores unknown names).
    row_group = pyarrow.parquet.read_metadata(output).row_group(0)
    columns = {
        column.path_in_schema: column
        for column in map(row_group.column, range(row_group.num_columns))
    }
    for name, encoding in migrate.COLUMN_ENCODINGS.items():
        assert encoding in columns[name].encodings
    for name in migrate.DICTIONARY_COLUMNS:
        assert "RLE_DICTIONARY" in columns[name].encodings
    for name in migrate.STATISTICS_COLUMNS:
        assert columns[name].is_stats_set


def _get_tool() -> str | None:
    return os.environ.get("YANNY_TOOL") or shutil.which(migrate.YANNY_TOOL)


@pytest.mark.parametrize("real", [False, True])
def test_migrate_parse_error(dirs: tuple[pathlib.Path, pathlib.Path], real: bool):
    """A file that cannot be parsed does not affect the others."""

    path = _write_yanny(dirs[0])
    bad = _write_yanny(dirs[0], "confSummaryF-1234.par")
    bad.write_text(bad.read_text()[:-500].rpartition("{")[0] + "{1.0 2")

    args: list[str] = []
    if real:
        if (tool := _get_tool()) is None:
            pytest.skip(f"{migrate.YANNY_TOOL} is not installed")
        args = ["--yanny-tool", tool]

    result = _run(*dirs, *args)
    assert result.exit_code == 1
    assert "0 from Parquet, 1 from Yanny" in result.output
    assert re.search(rf"Failed migrating {bad}: [\w-]+: failed to parse", result.output)

    expected = confSummary_to_dataframe(*_read_confSummary_raw(path))
    data = polars.read_parquet(_output(dirs[1]))
    assert_frame_equal(data, expected, check_exact=True)


def test_migrate_tool_in_path(
    dirs: tuple[pathlib.Path, pathlib.Path],
    monkeypatch: pytest.MonkeyPatch,
):
    """The tool is looked for in the path. Usage errors stop the migration."""

    _write_yanny(dirs[0])
    args = [str(dirs[0]), str(dirs[1])]

    bin_dir = dirs[0].with_name("bin")
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))

    result = CliRunner().invoke(migrate.migrate_confsummary_parquet, args)
    assert result.exit_code == 2
    assert "is not in the path" in result.output

    tool = bin_dir / migrate.YANNY_TOOL
    tool.write_text("#!/bin/sh\necho 'unexpected argument' >&2\nexit 2\n")
    tool.chmod(0o755)

    result = CliRunner().invoke(migrate.migrate_confsummary_parquet, args)
    assert result.exit_code == 1
    assert "exit status 2: unexpected argument" in result.output
    assert not dirs[1].exists()
