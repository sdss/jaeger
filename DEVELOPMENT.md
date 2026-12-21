# Development

This document explains how to set up a development environment for `jaeger`, and how to run the tests, linters, and type checker.

## Requirements

- Python 3.12 or newer.
- [uv](https://docs.astral.sh/uv/) to manage the virtual environment and the dependencies.
- A local PostgreSQL server with the [Q3C](https://github.com/segasai/q3c) extension, only if you want to run the database tests.
- A checkout of [fps_calibrations](https://github.com/sdss/fps_calibrations), needed by the tests and by any code that transforms coordinates.

## Setting up the environment

Clone the repository and create the virtual environment with all the development dependencies:

```console
git clone https://github.com/sdss/jaeger.git
cd jaeger
uv sync
```

`uv sync` creates a virtual environment in `.venv`, installs `jaeger` in editable mode, and installs the `dev` dependency group (`pytest`, `ruff`, `ty`, Sphinx, etc.) with the versions pinned in `uv.lock`. Run commands in the environment with `uv run` (for example `uv run jaeger --help`), or activate it with `source .venv/bin/activate`.

### Managing dependencies

Add or remove dependencies with `uv` instead of editing `pyproject.toml` by hand, so that `uv.lock` stays in sync:

```console
uv add <package>          # Runtime dependency.
uv add --dev <package>    # Development dependency.
uv remove <package>
uv lock --upgrade         # Upgrade the locked versions.
```

Always commit `pyproject.toml` and `uv.lock` together.

### Environment variables

Some parts of `jaeger` and the tests need the following variables:

- `WOKCALIB_DIR`: path to the wok calibrations in `fps_calibrations` (for example `fps_calibrations/apo/wok_calibs/sloanFlatCMM`).
- `PYTHONPATH`: must include the root of the `fps_calibrations` checkout, so that it can be imported.
- `OBSERVATORY`: `APO` or `LCO`. The tests use `APO`.
- `RS_VERSION`: the `robostrategy` run used to load designs (the tests use `eta-6`).

See `.github/workflows/test.yml` for the values used in CI.

## Testing

Tests use [pytest](https://docs.pytest.org) and live in `tests/`. Run them with:

```console
uv run pytest tests/
```

The tests use a virtual CAN interface (see `jaeger.testing`), so no hardware is needed. Coverage reports are written to the terminal, `coverage.xml`, and `htmlcov/`.

The database tests need a PostgreSQL database called `sdss5db_jaeger_test` with the `q3c` extension, populated from the dumps in `tests/data/sdss5db/`:

```console
createdb sdss5db_jaeger_test
psql -c "CREATE EXTENSION q3c;" -d sdss5db_jaeger_test
cd tests/data/sdss5db/targetdb
psql sdss5db_jaeger_test < targetdb.sql
psql sdss5db_jaeger_test < restore_sample_files.sql
cd ../opsdb_apo
psql sdss5db_jaeger_test < opsdb_apo.sql
```

To use a different database (for example, to run several test sessions at the same time without them interfering with each other, since the tests truncate some of the `opsdb` tables), copy it with `createdb -T sdss5db_jaeger_test <new-name>` and set the `JAEGER_TEST_DATABASE` environment variable to the new name.

Tests should be fast. The `vfps` fixture scales down the short fixed delays in `jaeger.fps`, `jaeger.commands.trajectory`, and `jaeger.testing`, and the `fast_sleep` fixture can do the same for other modules (for example `fast_sleep("jaeger.actor.commands.power")`). Mock hardware, long waits, and process-pool work (`kaiju` path planning, snapshots) unless that is what the test is about.

The scripts in `tests/hardware/` are meant to be run manually against real hardware and are not part of the test suite.

## Linting and formatting

We use [Ruff](https://docs.astral.sh/ruff/) for linting, import sorting, and formatting. The configuration is in `pyproject.toml` (line length of 88, and custom import sections for `typing` and the SDSS packages).

```console
uv run ruff check src/ tests/           # Lint.
uv run ruff check --fix src/ tests/     # Lint and fix what can be fixed automatically.
uv run ruff format src/ tests/          # Format.
```

CI runs `ruff check`, `ruff format --check`, and `ty check` on every push and pull request.

## Type checking

We use [ty](https://docs.astral.sh/ty/) for static type checking. The configuration is in the `[tool.ty]` section of `pyproject.toml`.

```console
uv run ty check
```

`typings/` contains minimal stubs for third-party packages (`astropy`, `peewee`) for which type inference is not useful. If a diagnostic cannot reasonably be fixed (for example an import of an optional package that is not installed), silence it with a targeted comment that names the rule, such as `# ty: ignore[import-not-found]`, rather than a blanket ignore.

## Documentation

The documentation is written with Sphinx and lives in `docs/sphinx/`. To build it and serve it with live reload, run:

```console
uv run nox -s docs-live
```

## Contributing changes

- Work in a branch and open a pull request against `main`.
- Add or update tests for any change in runtime behaviour, aiming for full coverage of the new or changed code.
- Make sure the tests, Ruff, and ty pass before requesting a review.
- Add an entry to `CHANGELOG.md` under `## Next release`, in the appropriate subsection and with a link to the pull request.
