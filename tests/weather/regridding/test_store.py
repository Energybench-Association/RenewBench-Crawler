# tests/weather/regridding/test_store.py
"""Tests for rbc.weather.regridding.store: HealpixZarrWriter."""

from collections.abc import Iterable
from pathlib import Path

import dask.array as dsa
import icechunk as ic
import numpy as np
import pandas as pd
import pytest
import xarray as xr
import zarr

from rbc.publish.stac import WORLD_BBOX
from rbc.weather.regridding.store import (
    _MAX_CELLS_PER_CHUNK,
    TIME_CHUNK,
    HealpixZarrWriter,
    repository_config,
    summarize_store,
)

# Cells per level in the synthetic pyramids, far below a real 12*4**N.
CELLS = 5


# ----------------------------------
# Synthetic data helpers
# ----------------------------------
def _make_ds(
    start: int, n: int, healpix_level: int = 7, healpix_order: str = "nested"
) -> xr.Dataset:
    """Build a tiny synthetic HEALPix-shaped Dataset for one level.

    Args:
        start (int): First time index value.
        n (int): Number of timesteps.
        healpix_level (int): Value for the healpix_level attr.
        healpix_order (str): Value for the healpix_order attr.

    Returns:
        xr.Dataset: Dataset with "time"/"cell" dims and one data variable.
    """
    time = np.arange(start, start + n)
    data = np.random.rand(n, CELLS)
    return xr.Dataset(
        {"T": (("time", "cell"), data)},
        coords={"time": time},
        attrs={"healpix_level": healpix_level, "healpix_order": healpix_order},
    )


def _make_level_pyramid(
    start: int,
    n: int,
    levels: list[float],
    name: str = "T",
    dim: str = "level",
    healpix_level: int = 4,
) -> dict[int, xr.Dataset]:
    """Build a single-level pyramid whose variable carries a vertical dimension.

    Args:
        start (int): First time index value.
        n (int): Number of timesteps.
        levels (list[float]): Vertical coordinate values.
        name (str): Data variable name. Defaults to "T".
        dim (str): Vertical dimension name. Defaults to "level".
        healpix_level (int): Pyramid level to key the dict by.

    Returns:
        dict[int, xr.Dataset]: Pyramid with one level.
    """
    ds = xr.Dataset(
        {name: (("time", dim, "cell"), np.random.rand(n, len(levels), CELLS))},
        coords={
            "time": np.arange(start, start + n),
            dim: np.asarray(levels, dtype=float),
        },
        attrs={"healpix_level": healpix_level, "healpix_order": "nested"},
    )
    return {healpix_level: ds}


def _make_pyramid(
    levels: list[int], start: int, n: int, **attrs
) -> dict[int, xr.Dataset]:
    """Build a small pyramid dict spanning multiple levels, same time range.

    Args:
        levels (list[int]): HEALPix levels to include.
        start (int): First time index value.
        n (int): Number of timesteps.
        **attrs: Overrides forwarded to _make_ds (healpix_level/healpix_order);
            healpix_level defaults to the level itself unless overridden.

    Returns:
        dict[int, xr.Dataset]: Pyramid keyed by level.
    """
    return {
        level: _make_ds(
            start,
            n,
            healpix_level=attrs.get("healpix_level", level),
            healpix_order=attrs.get("healpix_order", "nested"),
        )
        for level in levels
    }


def _named(pyramid: dict[int, xr.Dataset], name: str) -> dict[int, xr.Dataset]:
    """Rename a pyramid's single data variable.

    Args:
        pyramid (dict[int, xr.Dataset]): Pyramid to rename.
        name (str): New variable name.

    Returns:
        dict[int, xr.Dataset]: Pyramid with the variable renamed.
    """
    return {lvl: ds.rename_vars({"T": name}) for lvl, ds in pyramid.items()}


# ----------------------------------
# Fixtures and repository helpers
# ----------------------------------
class _TinyWriter(HealpixZarrWriter):
    """Writer whose reserved groups keep the synthetic pyramids' cell width.

    The real `_cell_coords()` asks grid-doctor for a level's 12*4**N cell
    centres, which these synthetic pyramids don't have and which needs
    grid-doctor installed. Everything tested here sits around that one call;
    `TestReserveLevels` covers it against the real thing.
    """

    @staticmethod
    def _cell_coords(
        level: int, ds: xr.Dataset, cells: np.ndarray | None = None
    ) -> xr.Dataset:
        """Attach a bare cell index of the synthetic width.

        Args:
            level (int): HEALPix level, unused.
            ds (xr.Dataset): Dataset to attach it to.
            cells (np.ndarray | None): Cell IDs, defaulting to the synthetic width.

        Returns:
            xr.Dataset: `ds` with a "cell" coordinate.
        """
        return ds.assign_coords(
            cell=np.arange(CELLS) if cells is None else cells,
        )


@pytest.fixture
def writer() -> HealpixZarrWriter:
    """Provide a writer whose reservations keep the synthetic cell width.

    Returns:
        HealpixZarrWriter: Writer with min_level=4.
    """
    return _TinyWriter(min_level=4)


@pytest.fixture
def repo(tmp_path: Path) -> ic.Repository:
    """Provide a fresh Icechunk repository in a temporary directory.

    Args:
        tmp_path (Path): Pytest-provided temporary directory.

    Returns:
        ic.Repository: The empty repository.
    """
    path = Path(tmp_path, "repository")
    path.mkdir(parents=True)
    return ic.Repository.open_or_create(ic.local_filesystem_storage(str(path)))


def _reserved(
    writer: HealpixZarrWriter,
    repo: ic.Repository,
    levels: Iterable[int],
    times: Iterable,
) -> ic.Session:
    """Reserve the groups a test writes into and return the open session.

    Args:
        writer (HealpixZarrWriter): Writer under test.
        repo (ic.Repository): Repository to reserve in.
        levels (Iterable[int]): HEALPix levels to reserve.
        times (Iterable): Timestamps to reserve the axis over.

    Returns:
        ic.Session: The coordinator's session, uncommitted.
    """
    session = repo.writable_session("main")
    writer.reserve_levels(session, pd.Index(list(times)), levels)
    return session


def _open(session: ic.Session, level: int = 4) -> xr.Dataset:
    """Open one level's group through a session.

    Args:
        session (ic.Session): Session to read through.
        level (int): HEALPix level. Defaults to 4.

    Returns:
        xr.Dataset: That level's group.
    """
    return xr.open_zarr(session.store, group=f"level_{level}")


def _codecs(session: ic.Session, variable: str = "T", level: int = 4) -> list[dict]:
    """Return the codec list Zarr recorded for one variable.

    Args:
        session (ic.Session): Session to read through.
        variable (str): Variable name. Defaults to "T".
        level (int): HEALPix level. Defaults to 4.

    Returns:
        list[dict]: The variable's "codecs" metadata entries.
    """
    array = zarr.open_array(session.store, path=f"level_{level}/{variable}", mode="r")
    return array.metadata.to_dict()["codecs"]


# ----------------------------------
# HealpixZarrWriter.reserve_levels
# ----------------------------------
class TestReserveLevels:
    """Tests for HealpixZarrWriter.reserve_levels()."""

    def test_creates_a_group_per_level_with_the_whole_axis(
        self, writer: HealpixZarrWriter, repo: ic.Repository
    ) -> None:
        """Every level gets its own group, holding the full reserved time axis.

        Args:
            writer (HealpixZarrWriter): Writer under test.
            repo (ic.Repository): Repository to reserve in.
        """
        session = _reserved(writer, repo, [4, 5, 7], range(3))

        for level in (4, 5, 7):
            opened = _open(session, level)
            assert list(opened["time"].values) == [0, 1, 2]
            assert opened.attrs["healpix_level"] == level
            assert opened.attrs["healpix_order"] == "nested"
            assert not opened.data_vars  # variables arrive with their first write

        # Where each level's values come from: the finest is the regrid itself
        assert _open(session, 4).attrs["grid_doctor_coarsened_from_level"] == 5
        assert _open(session, 5).attrs["grid_doctor_coarsened_from_level"] == 6
        assert "grid_doctor_coarsened_from_level" not in _open(session, 7).attrs

    def test_reserving_again_leaves_the_axis_alone(
        self, writer: HealpixZarrWriter, repo: ic.Repository
    ) -> None:
        """A second reservation over the same range is a no-op, not a duplicate.

        Every run reserves before handing out work, so a rerun must not grow
        the axis it already covers.

        Args:
            writer (HealpixZarrWriter): Writer under test.
            repo (ic.Repository): Repository to reserve in.
        """
        session = _reserved(writer, repo, [4], range(3))
        session.commit("first reservation")

        session = _reserved(writer, repo, [4], range(3))

        assert list(_open(session)["time"].values) == [0, 1, 2]

    def test_reserving_a_later_month_grows_the_axis(
        self, writer: HealpixZarrWriter, repo: ic.Repository
    ) -> None:
        """A later run's wider range extends the axis it already holds.

        Args:
            writer (HealpixZarrWriter): Writer under test.
            repo (ic.Repository): Repository to reserve in.
        """
        session = _reserved(writer, repo, [4], range(3))
        session.commit("first run")

        session = _reserved(writer, repo, [4], range(5))

        assert list(_open(session)["time"].values) == [0, 1, 2, 3, 4]

    def test_real_cell_coords_come_from_the_level_alone(
        self, repo: ic.Repository
    ) -> None:
        """The unpatched writer reserves a level's real HEALPix cell centres.

        They are a pure function of the level, so reserving needs no regridded
        data: that is what lets the coordinator create them before any fork.

        Args:
            repo (ic.Repository): Repository to reserve in.
        """
        pytest.importorskip("grid_doctor")
        session = _reserved(HealpixZarrWriter(min_level=1), repo, [1], range(2))

        opened = _open(session, 1)

        assert opened.sizes["cell"] == 12 * 4**1
        assert set(opened.coords) >= {"cell", "latitude", "longitude", "crs", "time"}
        assert opened["latitude"].min() >= -90 and opened["latitude"].max() <= 90
        # a subset marker from grid-doctor's own helper, wrong for a full level
        assert "grid_doctor_sparse" not in opened.attrs

    def test_given_cells_reserve_only_those(self, repo: ic.Repository) -> None:
        """A regional source's levels hold the cells it covers, not the sphere.

        Its pyramid arrives compact (BARRA2 R2 covers 140,594 of level 8's
        786,432 cells), so a group created over the full level would reject
        every write.

        Args:
            repo (ic.Repository): Repository to reserve in.
        """
        pytest.importorskip("grid_doctor")
        cells = np.array([0, 1, 2, 17, 40], dtype=np.int64)
        session = repo.writable_session("main")

        HealpixZarrWriter(min_level=1).reserve_levels(
            session, pd.Index(range(2)), [1], cells={1: cells}
        )

        opened = _open(session, 1)
        assert list(opened["cell"].values) == list(cells)
        # grid-doctor's marker belongs here: these cells really are a subset
        assert opened.attrs["grid_doctor_sparse"] == 1


# ----------------------------------
# HealpixZarrWriter._normalize_dim_order
# ----------------------------------
class TestNormalizeDimOrder:
    """Tests for HealpixZarrWriter._normalize_dim_order().

    xr.concat(), which builds the level/height dims, prepends the new dim,
    so variables arrive as "(level, time, cell)".
    """

    def test_every_vertical_dim_moves_between_time_and_cell(
        self, writer: HealpixZarrWriter
    ) -> None:
        """Each variable becomes (time, <vertical>, cell); surface ones are untouched.

        Args:
            writer (HealpixZarrWriter): Writer under test.
        """
        ds = xr.Dataset(
            {
                "t2m": (("time", "cell"), np.zeros((2, 5))),
                "ta": (("level", "time", "cell"), np.zeros((3, 2, 5))),
                "ta_height": (("height", "time", "cell"), np.zeros((2, 2, 5))),
                "t_model": (("model_level", "time", "cell"), np.zeros((4, 2, 5))),
                "tke": (("model_level_half", "time", "cell"), np.zeros((5, 2, 5))),
            }
        )

        result = writer._normalize_dim_order(ds)

        assert result["t2m"].dims == ("time", "cell")
        assert result["ta"].dims == ("time", "level", "cell")
        assert result["ta_height"].dims == ("time", "height", "cell")
        assert result["t_model"].dims == ("time", "model_level", "cell")
        assert result["tke"].dims == ("time", "model_level_half", "cell")


# ----------------------------------
# HealpixZarrWriter.append
# ----------------------------------
class TestAppend:
    """Tests for HealpixZarrWriter.append()."""

    def test_computes_each_block_once_for_all_levels(
        self, writer: HealpixZarrWriter, repo: ic.Repository
    ) -> None:
        """A time block is computed once and written to every level's group.

        The coarser levels derive from the finer ones, so computing a level
        at a time would repeat the regrid for each of them.

        Args:
            writer (HealpixZarrWriter): Writer under test.
            repo (ic.Repository): Repository to write into.
        """
        computed = []

        def count(block: np.ndarray) -> np.ndarray:
            """Record one computed block's shape and pass it through.

            Args:
                block (np.ndarray): The block being computed.

            Returns:
                np.ndarray: The same block.
            """
            computed.append(block.shape)
            return block

        pyramid = _make_pyramid([4, 5], start=0, n=48)
        finest = pyramid[5]["T"].chunk({"time": 24})
        pyramid[5] = pyramid[5].copy(
            data={"T": finest.data.map_blocks(count, meta=np.empty((0, 0)))}
        )
        pyramid[4] = pyramid[4].copy(data={"T": pyramid[5]["T"].data / 2})
        session = _reserved(writer, repo, [4, 5], range(48))

        writer.append(session, (2025, 1), pyramid)

        assert computed == [(24, CELLS), (24, CELLS)]

    def test_writes_every_level_of_the_pyramid(
        self, writer: HealpixZarrWriter, repo: ic.Repository
    ) -> None:
        """Each level's group receives the variable, not just one of them.

        Args:
            writer (HealpixZarrWriter): Writer under test.
            repo (ic.Repository): Repository to write into.
        """
        session = _reserved(writer, repo, [4, 5, 7], range(2))

        writer.append(session, (2025, 1), _make_pyramid([4, 5, 7], start=0, n=2))

        for level in (4, 5, 7):
            opened = _open(session, level)
            assert list(opened["time"].values) == [0, 1]
            assert not opened["T"].isnull().any()

    def test_drops_the_source_grid_attrs(
        self, writer: HealpixZarrWriter, repo: ic.Repository
    ) -> None:
        """The raw GRIB attributes don't reach the store, the CF ones do.

        A GRIB source describes its own grid on every variable it decodes, which on
        a HEALPix array is a grid the values no longer sit on.

        Args:
            writer (HealpixZarrWriter): Writer under test.
            repo (ic.Repository): Repository to write into.
        """
        pyramid = _make_pyramid([4], start=0, n=2)
        pyramid[4].attrs |= {
            "GRIB_edition": 1,
            "history": "GRIB to CDM+CF via cfgrib, source /lsdf/raw/era5.grib",
            "Conventions": "CF-1.7",
        }
        pyramid[4]["T"].attrs |= {
            "GRIB_gridType": "regular_ll",
            "GRIB_Nx": 1440,
            "units": "K",
            "long_name": "Temperature",
        }
        session = _reserved(writer, repo, [4], range(2))

        writer.append(session, (2025, 1), pyramid)

        opened = _open(session)
        assert "GRIB_edition" not in opened.attrs
        assert "history" not in opened.attrs
        assert opened.attrs["Conventions"] == "CF-1.7"
        assert not [key for key in opened["T"].attrs if key.startswith("GRIB_")]
        assert opened["T"].attrs["units"] == "K"
        assert opened["T"].attrs["long_name"] == "Temperature"
        # The caller's own pyramid is left as it was
        assert pyramid[4]["T"].attrs["GRIB_Nx"] == 1440

    def test_missing_min_level_raises(
        self, writer: HealpixZarrWriter, repo: ic.Repository
    ) -> None:
        """A pyramid missing the shared min_level raises ValueError.

        Args:
            writer (HealpixZarrWriter): Writer under test.
            repo (ic.Repository): Repository to write into.
        """
        session = _reserved(writer, repo, [7], range(2))
        pyramid = _make_pyramid([7], start=0, n=2)  # writer.min_level is 4

        with pytest.raises(ValueError, match="min_level"):
            writer.append(session, (2025, 1), pyramid)

    def test_re_appending_overwrites_in_place(
        self, writer: HealpixZarrWriter, repo: ic.Repository
    ) -> None:
        """Re-appending the same timestamps rewrites them instead of failing.

        How a task that died mid-write is retried: the checkpoint doesn't hold
        it, so the next run hands it out again and it overwrites what's there.

        Args:
            writer (HealpixZarrWriter): Writer under test.
            repo (ic.Repository): Repository to write into.
        """
        session = _reserved(writer, repo, [4, 7], range(3))
        writer.append(session, (2025, 1), _make_pyramid([4, 7], start=0, n=3))
        writer.append(session, (2025, 1), _make_pyramid([4, 7], start=0, n=3))

        opened = _open(session)
        assert list(opened["time"].values) == [0, 1, 2]
        assert bool(opened["T"].notnull().all())

    def test_two_forks_write_two_variables(
        self, writer: HealpixZarrWriter, repo: ic.Repository
    ) -> None:
        """Forks of one session write their own variables and merge back.

        What replaces the store lock: the coordinator reserved everything
        shared, so each fork creates only its own variable's array, whose path
        no other task writes.

        Args:
            writer (HealpixZarrWriter): Writer under test.
            repo (ic.Repository): Repository to write into.
        """
        session = _reserved(writer, repo, [4], range(3))
        forks = [session.fork(), session.fork()]

        writer.append(forks[0], (2025, 1), _named(_make_pyramid([4], 0, 3), "tas"))
        writer.append(forks[1], (2025, 1), _named(_make_pyramid([4], 0, 3), "clt"))
        session.merge(*forks)

        opened = _open(session)
        assert sorted(opened.data_vars) == ["clt", "tas"]
        assert not opened["tas"].isnull().any()
        assert not opened["clt"].isnull().any()

    def test_a_fork_may_not_grow_the_shared_time_axis(
        self, writer: HealpixZarrWriter, repo: ic.Repository
    ) -> None:
        """A fork writing past the reserved axis is refused, not merged.

        "time" is shared by every variable, so a fork extending it would race
        every other fork. Refusing names the real fault, a month the
        coordinator never reserved, instead of failing later in the merge.

        Args:
            writer (HealpixZarrWriter): Writer under test.
            repo (ic.Repository): Repository to write into.
        """
        session = _reserved(writer, repo, [4], range(3))
        fork = session.fork()

        with pytest.raises(ValueError, match="only the coordinator"):
            writer.append(fork, (2025, 2), _named(_make_pyramid([4], 3, 2), "tas"))

    def test_mismatched_healpix_attrs_raises(
        self, writer: HealpixZarrWriter, repo: ic.Repository
    ) -> None:
        """Appending data with a different healpix_order raises ValueError.

        Args:
            writer (HealpixZarrWriter): Writer under test.
            repo (ic.Repository): Repository to write into.
        """
        session = _reserved(writer, repo, [4, 7], range(3))
        mismatched = _make_pyramid([4, 7], start=0, n=3, healpix_order="ring")

        with pytest.raises(ValueError, match="healpix_order"):
            writer.append(session, (2025, 1), mismatched)

    def test_encoding_applied_on_first_write(
        self, writer: HealpixZarrWriter, repo: ic.Repository
    ) -> None:
        """A passed encoding packs the variable, and decodes back correctly.

        Args:
            writer (HealpixZarrWriter): Writer under test.
            repo (ic.Repository): Repository to write into.
        """
        pyramid = _make_pyramid([4], start=0, n=3)
        original = pyramid[4]["T"].values.copy()
        encoding = {
            "dtype": "int16",
            "scale_factor": 0.0001,
            "add_offset": 0.0,
            "_FillValue": -32767,
        }
        session = _reserved(writer, repo, [4], range(3))

        writer.append(session, (2025, 1), pyramid, encoding=encoding)

        on_disk = xr.open_zarr(session.store, group="level_4", mask_and_scale=False)
        assert on_disk["T"].dtype == np.dtype("int16")
        # packing and the codec pipeline apply together
        assert [c["name"] for c in _codecs(session)] == ["bytes", "blosc"]
        np.testing.assert_allclose(_open(session)["T"].values, original, atol=0.0001)

    def test_encoding_applied_when_adding_new_sibling_variable(
        self, writer: HealpixZarrWriter, repo: ic.Repository
    ) -> None:
        """A new sibling variable is packed too, independent of existing ones.

        Args:
            writer (HealpixZarrWriter): Writer under test.
            repo (ic.Repository): Repository to write into.
        """
        session = _reserved(writer, repo, [4], range(3))
        writer.append(session, (2025, 1), _make_pyramid([4], 0, 3))  # "T", unpacked

        second = _make_pyramid([4], start=0, n=3)
        second[4] = second[4].rename_vars({"T": "U"})
        original_u = second[4]["U"].values.copy()
        encoding = {
            "dtype": "int16",
            "scale_factor": 0.0001,
            "add_offset": 0.0,
            "_FillValue": -32767,
        }

        writer.append(session, (2025, 1), second, encoding=encoding)

        on_disk = xr.open_zarr(session.store, group="level_4", mask_and_scale=False)
        assert on_disk["T"].dtype == np.dtype("float64")  # untouched
        assert on_disk["U"].dtype == np.dtype("int16")
        np.testing.assert_allclose(_open(session)["U"].values, original_u, atol=0.0001)


# ----------------------------------
# HealpixZarrWriter — compression
# ----------------------------------
class TestCompression:
    """Tests for HealpixZarrWriter's compressor/shuffle codec pipeline."""

    @pytest.mark.parametrize(
        "compressor, shuffle, expected",
        [
            ("zlib", True, ["bytes", "blosc"]),  # the default
            ("zstd", True, ["bytes", "blosc"]),
            ("zlib", False, ["bytes", "gzip"]),
            ("zstd", False, ["bytes", "zstd"]),
            ("none", True, ["bytes"]),  # shuffle is ignored without a compressor
        ],
    )
    def test_pipeline_per_setting(
        self,
        repo: ic.Repository,
        compressor: str,
        shuffle: bool,
        expected: list[str],
    ) -> None:
        """Each (compressor, shuffle) choice maps to the right codecs and round-trips.

        Args:
            repo (ic.Repository): Repository to write into.
            compressor (str): Compressor setting under test.
            shuffle (bool): Shuffle setting under test.
            expected (list[str]): Expected codec names in the array metadata.
        """
        writer = _TinyWriter(min_level=4, compressor=compressor, shuffle=shuffle)
        pyramid = _make_pyramid([4], start=0, n=3)
        original = pyramid[4]["T"].values.copy()
        session = _reserved(writer, repo, [4], range(3))

        writer.append(session, (2025, 1), pyramid)

        codecs = _codecs(session)
        assert [c["name"] for c in codecs] == expected
        if expected[-1] == "blosc":
            assert codecs[-1]["configuration"]["cname"] == compressor
            assert codecs[-1]["configuration"]["clevel"] == 1
            assert codecs[-1]["configuration"]["shuffle"] == "shuffle"
        np.testing.assert_array_equal(_open(session)["T"].values, original)

    def test_level_below_one_raises(self) -> None:
        """Level 0 is rejected, since Blosc would silently write uncompressed."""
        with pytest.raises(ValueError, match="compression_level must be >= 1"):
            HealpixZarrWriter(min_level=4, compression_level=0)

    def test_unknown_compressor_raises(self) -> None:
        """An unknown compressor name is rejected."""
        with pytest.raises(ValueError, match="Unknown compressor"):
            HealpixZarrWriter(min_level=4, compressor="lz4")


# ----------------------------------
# HealpixZarrWriter._snap_to_lattice
# ----------------------------------
class TestSnapToLattice:
    """Tests for HealpixZarrWriter._snap_to_lattice().

    Regridding averages the source's evenly spaced values into arbitrary
    floats; snapping back onto the source's own step drops mantissa bits
    the source never carried.
    """

    STEP = 2**-10

    def _ds(self, values: list[float]) -> xr.Dataset:
        """Build a dask-backed one-variable Dataset with HEALPix attrs.

        Args:
            values (list[float]): Values for a single timestep.

        Returns:
            xr.Dataset: Dataset shaped like a regridded pyramid level.
        """
        data = dsa.from_array(np.array([values]), chunks=(1, 2))
        return xr.Dataset(
            {"T": (("time", "cell"), data, {"units": "K"})},
            coords={"time": [0], "latitude": ("cell", np.arange(float(len(values))))},
            attrs={"healpix_level": 4, "healpix_order": "nested"},
        )

    def test_snaps_onto_lattice_within_half_a_step(
        self, writer: HealpixZarrWriter
    ) -> None:
        """Values become exact multiples of the step, off by at most half a step.

        Half a step is the source's own resolution, so this is lossless
        relative to the source.

        Args:
            writer (HealpixZarrWriter): Writer under test.
        """
        values = list(np.random.default_rng(0).uniform(-50, 320, 50))
        snapped = writer._snap_to_lattice(self._ds(values), self.STEP)["T"].values[0]

        assert all(float(v / self.STEP).is_integer() for v in snapped)
        assert np.max(np.abs(snapped - values)) <= self.STEP / 2
        # sub-resolution values were never representable: snapping restores
        # the sparsity averaging destroyed
        drizzle = writer._snap_to_lattice(self._ds([self.STEP / 4, 0.0]), self.STEP)
        assert list(drizzle["T"].values[0]) == [0.0, 0.0]

    def test_preserves_nan_attrs_coords_and_laziness(
        self, writer: HealpixZarrWriter
    ) -> None:
        """NaN, attrs, coordinates and dask backing all survive.

        Dataset attrs matter beyond metadata: _validate_consistency() reads
        healpix_level/healpix_order off the snapped Dataset.

        Args:
            writer (HealpixZarrWriter): Writer under test.
        """
        out = writer._snap_to_lattice(self._ds([np.nan, 1.0]), self.STEP)

        assert np.isnan(out["T"].values[0][0])
        assert out.attrs == {"healpix_level": 4, "healpix_order": "nested"}
        assert out["T"].attrs == {"units": "K"}
        assert list(out["latitude"].values) == [0.0, 1.0]
        assert isinstance(out["T"].data, dsa.Array)

    def test_none_step_is_identity(self, writer: HealpixZarrWriter) -> None:
        """No step leaves the Dataset untouched.

        Args:
            writer (HealpixZarrWriter): Writer under test.
        """
        ds = self._ds([288.1234567])

        assert writer._snap_to_lattice(ds, None) is ds

    def test_append_writes_snapped_values(
        self, writer: HealpixZarrWriter, repo: ic.Repository
    ) -> None:
        """append() applies the step to what lands in the repository.

        Args:
            writer (HealpixZarrWriter): Writer under test.
            repo (ic.Repository): Repository to write into.
        """
        session = _reserved(writer, repo, [4], range(3))

        writer.append(
            session,
            (2025, 1),
            _make_pyramid([4], start=0, n=3),
            quantization_step=self.STEP,
        )

        assert np.all(np.mod(_open(session)["T"].values, self.STEP) == 0)


# ----------------------------------
# HealpixZarrWriter._chunk_shape
# ----------------------------------
class TestChunkShape:
    """Tests for HealpixZarrWriter._chunk_shape(), which bounds chunk bytes."""

    CODEC_LIMIT = 2**31 - 1

    def test_stays_under_the_codec_buffer_limit(
        self, writer: HealpixZarrWriter
    ) -> None:
        """The largest real shape (ICON Global, 10 model levels) stays under 2 GiB.

        One month of it as a single chunk would be ~94 GB.

        Args:
            writer (HealpixZarrWriter): Writer under test.
        """
        shape = (744, 10, 3_145_728)  # HEALPix L9, month of hourly data
        # dask, so this real-world shape costs no memory to describe
        da = xr.DataArray(
            dsa.zeros(shape, chunks=shape), dims=("time", "model_level", "cell")
        )

        chunks = writer._chunk_shape(da, {"dtype": "float32"}, TIME_CHUNK)

        assert np.prod(chunks) * 4 < self.CODEC_LIMIT

    def test_chunks_time_and_keeps_vertical_whole(
        self, writer: HealpixZarrWriter
    ) -> None:
        """Time is blocked, vertical levels stay whole, cell absorbs the rest.

        Args:
            writer (HealpixZarrWriter): Writer under test.
        """
        da = xr.DataArray(np.zeros((744, 3, 100_000)), dims=("time", "level", "cell"))

        t_chunk, lev_chunk, cell_chunk = writer._chunk_shape(
            da, {"dtype": "float32"}, TIME_CHUNK
        )

        assert t_chunk == 24
        assert lev_chunk == 3  # kept whole
        assert 0 < cell_chunk <= 100_000

    def test_small_arrays_are_not_over_chunked(self, writer: HealpixZarrWriter) -> None:
        """An array smaller than the budget is written as a single chunk.

        Args:
            writer (HealpixZarrWriter): Writer under test.
        """
        da = xr.DataArray(np.zeros((3, 5)), dims=("time", "cell"))

        assert writer._chunk_shape(da, {"dtype": "float64"}, TIME_CHUNK) == (3, 5)

    def test_encoded_dtype_drives_the_budget(self, writer: HealpixZarrWriter) -> None:
        """Packing to a narrower dtype allows proportionally more cells per chunk.

        Uses a time chunk far longer than the real one, which is what pushes
        the byte budget below the cell cap where it is observable at all.

        Args:
            writer (HealpixZarrWriter): Writer under test.
        """
        da = xr.DataArray(
            dsa.zeros((8_760, 5_000_000), chunks=(8_760, 5_000_000)),
            dims=("time", "cell"),
        )

        wide = writer._chunk_shape(da, {"dtype": "float64"}, 4_096)[1]
        narrow = writer._chunk_shape(da, {"dtype": "int16"}, 4_096)[1]

        assert narrow < _MAX_CELLS_PER_CHUNK  # else the cap, not the budget, decides
        # 4x, give or take integer-division rounding
        assert narrow == pytest.approx(wide * 4, rel=1e-6)

    def test_cell_chunk_is_capped_for_queries(self, writer: HealpixZarrWriter) -> None:
        """A real variable's chunk is bounded by cells, not by the byte budget.

        The budget alone would make a level-9 chunk ~700,000 cells wide, and a
        regional or point query reads whole chunks.

        Args:
            writer (HealpixZarrWriter): Writer under test.
        """
        da = xr.DataArray(
            dsa.zeros((744, 3_145_728), chunks=(744, 3_145_728)), dims=("time", "cell")
        )

        assert writer._chunk_shape(da, {"dtype": "float32"}, TIME_CHUNK) == (
            TIME_CHUNK,
            _MAX_CELLS_PER_CHUNK,
        )


# ----------------------------------
# HealpixZarrWriter — shared time axis across variables
# ----------------------------------
class TestSharedTimeAxis:
    """Tests for the group-wide time axis shared by every variable.

    "time" is one dimension shared by every variable, so it spans the whole
    run from the reservation on and the group stays readable part-way through
    a month.
    """

    def test_two_variables_across_two_months(
        self, writer: HealpixZarrWriter, repo: ic.Repository
    ) -> None:
        """Every variable stays full length, and readable part-way through.

        Args:
            writer (HealpixZarrWriter): Writer under test.
            repo (ic.Repository): Repository to write into.
        """
        session = _reserved(writer, repo, [4], range(5))
        for name in ("tas", "clt"):
            writer.append(session, (2025, 1), _named(_make_pyramid([4], 0, 3), name))
        writer.append(session, (2025, 2), _named(_make_pyramid([4], 3, 2), "tas"))

        # mid-month, with "clt" not yet written for the second month
        opened = _open(session)
        assert opened.sizes["time"] == 5
        assert not opened["tas"].isnull().any()
        assert bool(opened["clt"].isel(time=slice(3, 5)).isnull().all())

        writer.append(session, (2025, 2), _named(_make_pyramid([4], 3, 2), "clt"))

        opened = _open(session)
        assert list(opened["time"].values) == [0, 1, 2, 3, 4]
        assert not opened["tas"].isnull().any()
        assert not opened["clt"].isnull().any()

    def test_variable_added_later_is_backfilled_then_fillable(
        self, writer: HealpixZarrWriter, repo: ic.Repository
    ) -> None:
        """A variable added after the fact spans the full range, NaN until filled.

        Args:
            writer (HealpixZarrWriter): Writer under test.
            repo (ic.Repository): Repository to write into.
        """
        session = _reserved(writer, repo, [4], range(5))
        writer.append(session, (2025, 1), _named(_make_pyramid([4], 0, 3), "tas"))
        writer.append(session, (2025, 2), _named(_make_pyramid([4], 3, 2), "tas"))
        writer.append(session, (2025, 2), _named(_make_pyramid([4], 3, 2), "clt"))

        opened = _open(session)
        assert opened["clt"].sizes["time"] == 5
        assert bool(opened["clt"].isel(time=slice(0, 3)).isnull().all())
        assert not opened["clt"].isel(time=slice(3, 5)).isnull().any()

        # the skipped month can be filled in afterwards
        writer.append(session, (2025, 1), _named(_make_pyramid([4], 0, 3), "clt"))

        assert not _open(session)["clt"].isnull().any()

    def test_extension_is_built_lazily(
        self, writer: HealpixZarrWriter, repo: ic.Repository
    ) -> None:
        """Growing the axis stays lazy, and keeps the group's attrs.

        An eager template holds one full NaN array per variable in the group,
        gigabytes at a fine level, for chunks nothing has filled anyway.

        Args:
            writer (HealpixZarrWriter): Writer under test.
            repo (ic.Repository): Repository to write into.
        """
        session = _reserved(writer, repo, [4], range(3))
        writer.append(session, (2025, 1), _named(_make_pyramid([4], 0, 3), "tas"))
        existing = _open(session)

        template = HealpixZarrWriter._blank_extension(existing, pd.Index([3, 4, 5]))

        assert set(template.data_vars) == {"tas"}
        assert isinstance(template["tas"].data, dsa.Array)
        assert template.attrs == existing.attrs

    def test_out_of_order_month_raises(
        self, writer: HealpixZarrWriter, repo: ic.Repository
    ) -> None:
        """Timestamps before the reserved range need inserting, so they're refused.

        Args:
            writer (HealpixZarrWriter): Writer under test.
            repo (ic.Repository): Repository to write into.
        """
        session = _reserved(writer, repo, [4], range(3, 5))
        writer.append(session, (2025, 2), _named(_make_pyramid([4], 3, 2), "tas"))

        with pytest.raises(ValueError, match="chronological order"):
            writer.append(session, (2025, 1), _named(_make_pyramid([4], 0, 3), "tas"))

    def test_off_axis_timestamps_raise(
        self, writer: HealpixZarrWriter, repo: ic.Repository
    ) -> None:
        """Stamps that interleave with the reserved ones are named as off the axis.

        What a source stamping on a clock other than the reserved one looks
        like, not an out-of-order month, though it lands before the last
        reserved stamp just the same.

        Args:
            writer (HealpixZarrWriter): Writer under test.
            repo (ic.Repository): Repository to write into.
        """
        hours = pd.date_range("2025-01-01", periods=3, freq="1h")
        session = _reserved(writer, repo, [4], hours)
        on_axis = _named(_make_pyramid([4], 0, 3), "tas")
        on_axis[4] = on_axis[4].assign_coords(time=hours)
        writer.append(session, (2025, 1), on_axis)

        off_axis = _named(_make_pyramid([4], 0, 2), "uas")
        off_axis[4] = off_axis[4].assign_coords(time=hours[:2] + pd.Timedelta("30min"))

        with pytest.raises(ValueError, match="aren't on"):
            writer.append(session, (2025, 1), off_axis)


# ----------------------------------
# HealpixZarrWriter — vertical dimensions
# ----------------------------------
class TestVerticalDims:
    """Tests for vertical-dimension resolution across differing level sets.

    A group holds one coordinate array per dimension name, so variables
    whose level sets differ (confirmed on real BARRA2 data: "ta" on
    [1000, 950] but "ua" on [1000]) need numbered siblings.
    """

    def test_identical_level_sets_share_coordinate(
        self, writer: HealpixZarrWriter, repo: ic.Repository
    ) -> None:
        """Two variables with the same levels share one coordinate.

        Args:
            writer (HealpixZarrWriter): Writer under test.
            repo (ic.Repository): Repository to write into.
        """
        session = _reserved(writer, repo, [4], range(3))
        writer.append(session, (2025, 1), _make_level_pyramid(0, 3, [1000.0, 950.0]))
        writer.append(
            session, (2025, 1), _make_level_pyramid(0, 3, [1000.0, 950.0], name="U")
        )

        opened = _open(session)
        assert opened["T"].dims == ("time", "level", "cell")
        assert opened["U"].dims == ("time", "level", "cell")
        assert "level_1" not in opened.sizes

    def test_differing_level_sets_get_numbered_siblings(
        self, writer: HealpixZarrWriter, repo: ic.Repository
    ) -> None:
        """New level sets get the next free sibling; a matching sibling is reused.

        Args:
            writer (HealpixZarrWriter): Writer under test.
            repo (ic.Repository): Repository to write into.
        """
        session = _reserved(writer, repo, [4], range(3))
        for name, levels in [
            ("T", [1000.0, 950.0]),  # first -> "level"
            ("U", [1000.0]),  # differs -> "level_1"
            ("V", [1000.0]),  # matches U -> reuses "level_1"
            ("W", [900.0]),  # differs again -> "level_2"
        ]:
            writer.append(
                session, (2025, 1), _make_level_pyramid(0, 3, levels, name=name)
            )

        opened = _open(session)
        dims = {v: opened[v].dims[1] for v in ("T", "U", "V", "W")}
        assert dims == {"T": "level", "U": "level_1", "V": "level_1", "W": "level_2"}
        assert list(opened["level"].values) == [1000.0, 950.0]
        assert list(opened["level_1"].values) == [1000.0]
        assert list(opened["level_2"].values) == [900.0]
        assert "level_3" not in opened.sizes

    def test_height_resolved_independently_of_level(
        self, writer: HealpixZarrWriter, repo: ic.Repository
    ) -> None:
        """A "height" dim gets its own numbering, unaffected by "level".

        Args:
            writer (HealpixZarrWriter): Writer under test.
            repo (ic.Repository): Repository to write into.
        """
        session = _reserved(writer, repo, [4], range(3))
        writer.append(
            session, (2025, 1), _make_level_pyramid(0, 3, [50.0, 100.0], dim="height")
        )
        writer.append(
            session,
            (2025, 1),
            _make_level_pyramid(0, 3, [100.0], name="U", dim="height"),
        )

        opened = _open(session)
        assert opened["T"].dims == ("time", "height", "cell")
        assert opened["U"].dims == ("time", "height_1", "cell")
        assert "level" not in opened.sizes


# ----------------------------------
# repository_config
# ----------------------------------
class TestRepositoryConfig:
    """Tests for repository_config()."""

    def test_splits_manifests_along_time(self) -> None:
        """Every array is split, by time chunks rather than by timesteps.

        A split size is counted in chunks; passing timesteps silently produces
        one manifest per array again, which is what this guards.
        """
        ((condition, dims),) = repository_config().manifest.splitting.split_sizes
        ((dim, size),) = dims

        assert condition == ic.ManifestSplitCondition.AnyArray()
        # the dim conditions compare by identity, so this reads the repr
        assert 'dimension_name("time")' in repr(dim)
        assert size == 31  # time chunks, i.e. a month of hourly data

    def test_a_long_array_really_gets_more_than_one_manifest(
        self, tmp_path: Path
    ) -> None:
        """The condition matches, so a long time axis is split in fact.

        A condition that matches nothing is silently a no-op, which is how a
        split size given in timesteps rather than chunks goes unnoticed.

        Args:
            tmp_path (Path): Pytest-provided temporary directory.
        """
        steps = 70 * TIME_CHUNK  # 70 time chunks, split into three manifests

        def _manifest_count(config: ic.RepositoryConfig | None, name: str) -> int:
            path = Path(tmp_path, name)
            path.mkdir(parents=True)
            repo = ic.Repository.create(
                ic.local_filesystem_storage(str(path)), config=config
            )
            writer = _TinyWriter(min_level=4)
            session = repo.writable_session("main")
            writer.reserve_levels(session, pd.Index(range(steps)), [4])
            writer.append(session, (2025, 1), _make_pyramid([4], 0, steps))
            return len(repo.list_manifest_files(session.commit("one write")))

        assert _manifest_count(repository_config(), "split") > _manifest_count(
            None, "unsplit"
        )


# ----------------------------------
# summarize_store
# ----------------------------------
class _GeoWriter(_TinyWriter):
    """Writer whose reserved groups also carry cell centres, as grid-doctor's do.

    `summarize_store()` reads "latitude" and "longitude" back, so the synthetic
    groups need them; the real coordinates come from grid-doctor and are
    covered by `TestReserveLevels`.
    """

    @staticmethod
    def _cell_coords(
        level: int, ds: xr.Dataset, cells: np.ndarray | None = None
    ) -> xr.Dataset:
        """Attach a cell index of the synthetic width plus centres on a diagonal.

        Args:
            level (int): HEALPix level, unused.
            ds (xr.Dataset): Dataset to attach them to.
            cells (np.ndarray | None): Cell IDs, defaulting to the synthetic width.

        Returns:
            xr.Dataset: `ds` with "cell", "latitude" and "longitude".
        """
        ids = np.arange(CELLS) if cells is None else cells
        return ds.assign_coords(
            cell=ids,
            latitude=("cell", np.linspace(-40.0, -10.0, ids.size)),
            longitude=("cell", np.linspace(112.0, 155.0, ids.size)),
        )


def _written(repo: ic.Repository, pyramid: dict[int, xr.Dataset], **cells) -> None:
    """Reserve and fill a pyramid in one commit.

    Args:
        repo (ic.Repository): Repository to write into.
        pyramid (dict[int, xr.Dataset]): The pyramid to write.
        **cells: Passed to `reserve_levels` as its `cells` mapping, keyed by level.
    """
    writer = _GeoWriter(min_level=min(pyramid))
    session = repo.writable_session("main")
    times = pd.Index(next(iter(pyramid.values()))["time"].values)
    writer.reserve_levels(
        session, times, sorted(pyramid), cells=cells.get("cells") or None
    )
    writer.append(session, (2025, 1), pyramid)
    session.commit("one write")


class TestSummarizeStore:
    """Tests for summarize_store()."""

    def test_reads_back_what_the_writer_wrote(self, repo: ic.Repository) -> None:
        """Happy path: every level, its cells, its variables and the shared axis.

        Args:
            repo (ic.Repository): Empty repository fixture.
        """
        pyramid = _named(_make_pyramid([4, 5], 0, 3), "temperature")
        for ds in pyramid.values():
            ds["temperature"].attrs.update(
                {"units": "K", "long_name": "Air temperature", "cell_methods": "mean"}
            )
        _written(repo, pyramid)

        summary = summarize_store(repo.readonly_session("main"))

        assert [lv.level for lv in summary.levels] == [4, 5]
        assert [lv.group for lv in summary.levels] == ["level_4", "level_5"]
        assert summary.levels[0].n_cells == CELLS
        assert summary.levels[0].cell_extent == [0, CELLS - 1]
        assert summary.levels[0].variables == ["temperature"]
        assert summary.order == "nested"
        assert len(summary.times) == 3  # the synthetic axis is a plain range
        assert summary.vertical == []

        (variable,) = summary.variables
        assert variable.name == "temperature"
        assert variable.dimensions == ["time", "cell"]
        assert variable.unit == "K"
        assert variable.description == "Air temperature; cell methods: mean"

    def test_a_vertical_axis_is_read_with_its_values(self, repo: ic.Repository) -> None:
        """Happy path: a 3D variable's vertical coordinate ends up in the summary.

        Args:
            repo (ic.Repository): Empty repository fixture.
        """
        pyramid = _make_level_pyramid(0, 2, [1000.0, 850.0], healpix_level=4)
        pyramid[4]["level"].attrs.update({"units": "hPa", "long_name": "Pressure"})
        _written(repo, pyramid)

        summary = summarize_store(repo.readonly_session("main"))

        (vertical,) = summary.vertical
        assert (vertical.name, vertical.unit) == ("level", "hPa")
        assert vertical.values == [1000.0, 850.0]
        assert vertical.description == "Pressure"
        assert summary.variables[0].dimensions == ["time", "level", "cell"]

    def test_a_regional_level_gets_a_box_from_its_cell_centres(
        self, repo: ic.Repository
    ) -> None:
        """Happy path: a level holding part of the sphere is bounded by its centres.

        Args:
            repo (ic.Repository): Empty repository fixture.
        """
        _written(repo, _make_pyramid([4], 0, 2))

        summary = summarize_store(repo.readonly_session("main"))

        assert summary.bbox == [112.0, -40.0, 155.0, -10.0]

    def test_a_complete_level_gets_the_whole_world(self, repo: ic.Repository) -> None:
        """Happy path: a level holding all 12 * 4**N cells covers `WORLD_BBOX`.

        Args:
            repo (ic.Repository): Empty repository fixture.
        """
        cells = np.arange(12, dtype=np.int64)  # every cell of level 0
        ds = xr.Dataset(
            {"T": (("time", "cell"), np.random.rand(2, cells.size))},
            coords={"time": np.arange(2)},
            attrs={"healpix_level": 0, "healpix_order": "nested"},
        )
        _written(repo, {0: ds}, cells={0: cells})

        summary = summarize_store(repo.readonly_session("main"))

        assert summary.levels[0].n_cells == 12
        assert summary.bbox == WORLD_BBOX

    def test_an_empty_repository_has_nothing_to_describe(
        self, repo: ic.Repository
    ) -> None:
        """Failure path: a repository without a level group raises.

        Args:
            repo (ic.Repository): Empty repository fixture.
        """
        with pytest.raises(ValueError, match="no 'level_<N>' group"):
            summarize_store(repo.readonly_session("main"))

    def test_a_group_without_cell_coordinates_raises(self, repo: ic.Repository) -> None:
        """Failure path: a group this writer didn't write is refused, not guessed.

        Args:
            repo (ic.Repository): Empty repository fixture.
        """
        session = repo.writable_session("main")
        xr.Dataset({"T": ("cell", np.zeros(3))}).to_zarr(
            session.store, group="level_4", mode="a"
        )
        session.commit("a group from somewhere else")

        with pytest.raises(ValueError, match="no cell coordinates"):
            summarize_store(repo.readonly_session("main"))
