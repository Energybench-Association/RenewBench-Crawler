"""STORE.

Zarr writer for regridded HEALPix pyramids, per the weather Zarr contract
(modeled on DKRZ's Waterpark).
"""

import time
from collections.abc import Hashable, Iterable, Mapping
from typing import Literal, NamedTuple, TypeAlias

import dask
import dask.array
import icechunk as ic
import numpy as np
import pandas as pd
import xarray as xr
import zarr
from loguru import logger
from tqdm import tqdm
from zarr.codecs import BloscCodec, GzipCodec, ZstdCodec
from zarr.errors import GroupNotFoundError

from rbc.publish.stac import (
    WORLD_BBOX,
    CubeVariable,
    LevelInfo,
    StoreSummary,
    VerticalDim,
    bbox_from_coords,
)

# A writable session, or one of its forks: both carry the `store` written through.
# Annotated as a TypeAlias because the pre-commit mypy runs without icechunk
# installed, where a plain assignment is a value and not a type.
SessionLike: TypeAlias = ic.Session | ic.ForkSession

# Vertical dimensions the contract uses, in the order they appear between
# "time" and "cell". A store holds one coordinate array per dimension name, so
# variables whose level sets differ get numbered siblings ("level",
# "level_1", ...) -- see _resolve_vertical_dim().
_VERTICAL_DIMS = ("level", "height", "model_level", "model_level_half")

# Uncompressed bytes per Zarr chunk, kept well inside the codecs' 2 GiB
# buffer limit.
_TARGET_CHUNK_BYTES = 64 * 1024**2

# Cells per chunk, capping what the byte budget alone would allow. A regional
# or point query reads whole chunks, so the width of this dimension sets what
# it costs: ten years over Germany at level 9 is 10.7 GiB here against 228 GiB
# at the budget's own 699,050. Measured on real BARRA2 R2 data (temperature,
# wind, precipitation) the narrower chunk costs no stored bytes and writes
# ~20% faster. 4**7 aligns a chunk with one level-(N-7) parent, so a disc
# query touches as few chunks as the pyramid allows.
_MAX_CELLS_PER_CHUNK = 4**7

# Cell-ordering scheme grid-doctor stamps on every pyramid it builds. Used
# when reserving a store before any pyramid exists; a divergence surfaces at
# the first write, in _validate_consistency().
HEALPIX_ORDER = "nested"

# Timesteps per chunk. Divides every real month length (hourly months are
# multiples of 24, 20-minute months multiples of 72), so a month written as
# one region starts on a chunk boundary.
TIME_CHUNK = 24

# Default megabytes of pyramid computed and written at a time; GridRegridder
# sizes its source chunks by the same budget.
DEFAULT_BLOCK_MB = 512

# Source chunks one block may pull through the regrid. Each is already sized
# to the memory budget, so this bounds the input side for pyramids small
# enough that the budget alone would allow a whole month per block.
_MAX_CHUNKS_PER_BLOCK = 4

# Time chunks one manifest covers. 31 is a month of hourly data, so a monthly
# commit rewrites one manifest, or two where the month straddles a boundary.
# See repository_config() for why that matters.
_TIME_CHUNKS_PER_MANIFEST = 31


def repository_config() -> ic.RepositoryConfig:
    """Return the repository settings a HEALPix pyramid needs.

    Without manifest splitting, every commit rewrites an array's entire
    manifest, so a run's manifest bytes grow with the square of its months.
    Splitting along time bounds that: a month's commit touches only the
    manifests covering its own timesteps. The pyramid makes this acute --
    a level-11 variable holds over a million chunk references per year, at
    about 17.8 bytes each.

    Split sizes count chunks, not timesteps.

    Returns:
        ic.RepositoryConfig: Config to open or create a pyramid repository
            with, and to persist via `Repository.save_config()`.
    """
    splitting = ic.ManifestSplittingConfig.from_dict(
        {
            ic.ManifestSplitCondition.AnyArray(): {
                ic.ManifestSplitDimCondition.DimensionName(
                    "time"
                ): _TIME_CHUNKS_PER_MANIFEST
            }
        }
    )
    return ic.RepositoryConfig(manifest=ic.ManifestConfig(splitting=splitting))


def summarize_store(session: SessionLike) -> StoreSummary:
    """Read what a pyramid repository holds, as its STAC records describe it.

    The inverse of what `HealpixZarrWriter` wrote, read from the store itself
    rather than from the run's config: one group per level, every variable of a
    level on the group's shared time axis.

    Reserved timesteps that no task filled are part of that axis, and so of the
    time range reported here. Keeping the two the same is the caller's
    completeness gate, not this function's.

    Args:
        session (SessionLike): Session to read through, e.g. a readonly one at
            the release's tag.

    Returns:
        StoreSummary: What the repository holds, levels coarsest first.

    Raises:
        ValueError: If the repository holds no level group, or a group has no
            cell coordinates, i.e. was not written by `HealpixZarrWriter`.
    """
    try:
        root = zarr.open_group(session.store, mode="r")
        found = sorted(
            int(name.removeprefix("level_"))
            for name in root.group_keys()
            if name.startswith("level_")
        )
    except GroupNotFoundError:
        found = []
    if not found:
        raise ValueError("The repository holds no 'level_<N>' group to describe.")

    level_infos: list[LevelInfo] = []
    variables: dict[str, CubeVariable] = {}
    vertical: dict[str, VerticalDim] = {}
    ds = xr.Dataset()
    for level in found:  # ascending, so the last one read is the finest
        group = level_group(level)
        ds = xr.open_zarr(session.store, group=group)
        # `variables`, not `coords`: whether a cell centre comes back as a
        # coordinate depends on a data variable naming it, which holds for a
        # filled group but not for one that was only ever reserved.
        if "latitude" not in ds.variables:
            raise ValueError(f"Group '{group}' has no cell coordinates.")

        cells = ds["cell"].values
        # A real variable always has time; a cell centre never does
        held = {str(n): da for n, da in ds.data_vars.items() if "time" in da.dims}
        level_infos.append(
            LevelInfo(
                level=level,
                group=group,
                n_cells=int(cells.size),
                cell_extent=[int(cells[0]), int(cells[-1])],
                variables=sorted(held),
            )
        )
        for name, da in held.items():
            variables.setdefault(name, _as_cube_variable(name, da))
        for dim in ds.sizes:
            if dim not in ("time", "cell") and dim in ds.coords:
                vertical.setdefault(str(dim), _as_vertical_dim(str(dim), ds[dim]))

    finest = level_infos[-1]
    bbox = (
        list(WORLD_BBOX)
        if finest.n_cells == 12 * 4**finest.level
        else bbox_from_coords(ds["latitude"].values, ds["longitude"].values)
    )
    return StoreSummary(
        levels=level_infos,
        variables=[variables[name] for name in sorted(variables)],
        vertical=[vertical[name] for name in sorted(vertical)],
        times=pd.DatetimeIndex(ds["time"].values),
        bbox=bbox,
        order=str(ds.attrs.get("healpix_order", HEALPIX_ORDER)),
    )


def _as_cube_variable(name: str, da: xr.DataArray) -> CubeVariable:
    """Describe one stored variable for the datacube extension.

    Args:
        name (str): The variable's name.
        da (xr.DataArray): The variable, for its dimensions and attributes.

    Returns:
        CubeVariable: Its name, dimensions, unit and description. Unit and
            description are whatever the source carried through the regrid
            ("units", "long_name", "cell_methods"); the unit is empty where the
            source named none.
    """
    text = str(da.attrs.get("long_name") or name)
    if methods := da.attrs.get("cell_methods"):
        text = f"{text}; cell methods: {methods}"
    return CubeVariable(
        name=name,
        dimensions=[str(dim) for dim in da.dims],
        unit=str(da.attrs.get("units", "")),
        description=text,
    )


def _as_vertical_dim(name: str, coord: xr.DataArray) -> VerticalDim:
    """Describe one stored vertical axis for the datacube extension.

    Args:
        name (str): The dimension's name, e.g. "level".
        coord (xr.DataArray): Its coordinate, for the values and attributes.

    Returns:
        VerticalDim: Its name, values, unit and description.
    """
    return VerticalDim(
        name=name,
        values=[float(value) for value in coord.values],
        unit=str(coord.attrs.get("units", "")),
        description=str(coord.attrs.get("long_name") or name),
    )


def without_source_attrs(ds: xr.Dataset) -> xr.Dataset:
    """Drop the raw file's attributes that the regrid makes wrong or private.

    cfgrib copies the GRIB message's keys onto the dataset and onto every variable
    it decodes, the source grid among them ("GRIB_gridType", "GRIB_Nx", "GRIB_Ny"
    and the corner coordinates), which on a HEALPix array describes a grid the
    values no longer sit on. "history" goes as well: cfgrib writes the path of the
    file it read into it, which has no place in a published store. The CF
    attributes stay, and a NetCDF source carries none of these to begin with.

    Args:
        ds (xr.Dataset): One level of a task's pyramid.

    Returns:
        xr.Dataset: The same data, without those attributes.
    """
    cleaned = ds.copy()
    for holder in (cleaned, *cleaned.variables.values()):
        holder.attrs = {
            key: value
            for key, value in holder.attrs.items()
            if not str(key).startswith("GRIB_") and key != "history"
        }
    return cleaned


def level_group(level: int) -> str:
    """Return the repository group one HEALPix level is written to.

    Args:
        level (int): HEALPix level.

    Returns:
        str: e.g. "level_8".
    """
    return f"level_{level}"


def bytes_per_timestep(ds: xr.Dataset) -> int:
    """Return the bytes one timestep of `ds` occupies in memory.

    Args:
        ds (xr.Dataset): Dataset to measure.

    Returns:
        int: Bytes per timestep, summed over the data variables.
    """
    total = 0
    for da in ds.data_vars.values():
        cells = int(np.prod([s for d, s in da.sizes.items() if d != "time"]))
        total += cells * da.dtype.itemsize
    return total


class _LevelPlan(NamedTuple):
    """One level's reserved arrays, waiting for their values.

    Attributes:
        group (str): Group this level is written to, e.g. "level_8".
        ds (xr.Dataset): Single-variable Dataset to write.
        variable (Hashable): That variable's name.
        start (int): Index on the group's time axis where `ds` begins.
    """

    group: str
    ds: xr.Dataset
    variable: Hashable
    start: int


class HealpixZarrWriter:
    """Writes regridded HEALPix pyramids into one Icechunk repository's level groups.

    One repository per (model_name, time_res), one group "level_<N>" per
    pyramid level. Surface, pressure-level, height-level, and model-level
    variables coexist in one group, distinguished by their own dimensions
    (e.g. [time, cell] vs. [time, level, cell]).

    The session is passed per call, not held: the coordinator reserves through
    its `Session`, and each worker fills through its own `ForkSession`. Nothing
    here commits; the coordinator does that once per month, after merging the
    forks it handed out.

    Attributes:
        min_level (int): Shared coarsest HEALPix level, validated against
            every incoming pyramid.
        compressors (tuple | None): Codec pipeline applied on a variable's
            first write; None writes raw bytes.
        block_bytes (int): Memory budget for one time block of the pyramid.
    """

    def __init__(
        self,
        min_level: int,
        compressor: str = "zlib",
        compression_level: int = 1,
        shuffle: bool = True,
        block_memory_mb: int = DEFAULT_BLOCK_MB,
    ) -> None:
        """Initializes the instance.

        Args:
            min_level (int): Shared coarsest HEALPix level across sources.
            compressor (str): "zlib", "zstd", or "none". Defaults to "zlib".
            compression_level (int): Codec level, >= 1. Defaults to 1.
            shuffle (bool): Byte-shuffle before compressing, the filter NetCDF
                itself uses (measured ~1.4x smaller on packed int32). Ignored
                for "none". Defaults to True.
            block_memory_mb (int): How much of the pyramid to compute and
                write at a time (see `_block_timesteps()`). Lower it on a
                memory-tight node, raise it for longer Zarr time chunks and
                fewer blocks per task.

        Raises:
            ValueError: If `compressor` is unknown or `compression_level` < 1.
        """
        self.min_level = min_level
        self.block_bytes = block_memory_mb * 1024**2
        self.compressors = self._build_compressors(
            compressor, compression_level, shuffle
        )

    @staticmethod
    def _build_compressors(compressor: str, level: int, shuffle: bool) -> tuple | None:
        """Build the Zarr codec pipeline for one (compressor, level, shuffle) choice.

        Shuffle isn't a standalone Zarr v3 codec, so shuffled pipelines go
        through Blosc (which bundles it with zlib/zstd) and unshuffled ones
        use the plain Gzip/Zstd codecs. Measured on real BARRA2 data: shuffle
        is what makes packed int32 compress well (the level barely matters),
        and Blosc's zstd needs a higher level than zlib to match it.

        Args:
            compressor (str): "zlib", "zstd", or "none".
            level (int): Codec level, >= 1.
            shuffle (bool): Whether to byte-shuffle before compressing.

        Returns:
            tuple | None: Codecs for `to_zarr()`'s "compressors" encoding;
                None for "none".

        Raises:
            ValueError: If `compressor` is unknown or `level` < 1.
        """
        if compressor == "none":
            return None
        if compressor not in ("zlib", "zstd"):
            raise ValueError(
                f"Unknown compressor {compressor!r}; expected 'zlib', 'zstd' or 'none'."
            )
        if level < 1:
            raise ValueError(
                f"compression_level must be >= 1, got {level}; pass "
                "compressor='none' to write uncompressed."
            )
        if shuffle:
            cname: Literal["zlib", "zstd"] = "zlib" if compressor == "zlib" else "zstd"
            return (BloscCodec(cname=cname, clevel=level, shuffle="shuffle"),)
        if compressor == "zlib":
            return (GzipCodec(level=level),)
        return (ZstdCodec(level=level),)

    def append(
        self,
        session: SessionLike,
        task: tuple,
        pyramid: dict[int, xr.Dataset],
        encoding: dict | None = None,
        quantization_step: float | None = None,
    ) -> None:
        """Write one task's single-variable pyramid into every level's group.

        Each level's variable is first reserved over the time range it needs,
        all NaN, then filled one time block at a time, every level from the
        same computation, so a whole month's pyramid is never in memory at
        once. Nothing is committed here: the caller's session or fork carries
        the writes, and `GridRegridder.mark_done()` belongs after the commit
        that makes them durable.

        Args:
            session (SessionLike): Session or fork to write through. A worker
                passes the `ForkSession` it was handed.
            task (tuple): Task identifier, used for logging and errors.
            pyramid (dict[int, xr.Dataset]): HEALPix pyramid to write, keyed
                by level, each level carrying exactly one data variable.
            encoding (dict | None): Packing for that variable (e.g.
                `{"dtype": "int32", "scale_factor": ...}`), merged with this
                writer's compression and applied on its first write only.
            quantization_step (float | None): Source precision step to snap
                values onto (see `GridRegridder.quantization_step()`). None
                writes values unchanged.

        Raises:
            ValueError: If the pyramid is missing the shared `min_level`; if a
                group's `healpix_level`/`healpix_order` don't match the
                incoming data; or if the new timestamps start before the
                group's existing range.
        """
        if self.min_level not in pyramid:
            raise ValueError(
                f"Pyramid for task {task} does not include the shared min_level "
                f"({self.min_level}); got levels {sorted(pyramid)}."
            )

        task_start = time.time()
        chunk, block = self._block_timesteps(pyramid)
        plans = [
            self._reserve_level(
                session,
                level_group(level),
                self._snap_to_lattice(
                    self._normalize_dim_order(without_source_attrs(ds)),
                    quantization_step,
                ),
                task,
                encoding,
                chunk,
            )
            for level, ds in pyramid.items()
        ]
        self._fill_blocks(session, plans, block, task)
        logger.info(
            f"Task {task}: all {len(pyramid)} levels written "
            f"({time.time() - task_start:.1f}s total)."
        )

    def reserve_levels(
        self,
        session: SessionLike,
        times: pd.DatetimeIndex,
        levels: Iterable[int],
        cells: Mapping[int, np.ndarray] | None = None,
    ) -> None:
        """Create or extend each level's group to span `times`, before any fill.

        Runs in the coordinator, never in a fork: the time axis and the cell
        coordinates are shared by every variable, and two forks creating the
        same array cannot be merged.

        Reserving the whole run's axis up front is what lets workers write
        months in any order: the axis can only grow forwards, so a worker
        reaching February first would otherwise lock January out. Reserved
        timesteps cost almost nothing, since unwritten chunks equal the fill
        value and are not stored.

        Args:
            session (SessionLike): The coordinator's writable session.
            times (pd.DatetimeIndex): Every timestamp the run will write.
            levels (Iterable[int]): HEALPix levels to reserve. The finest of
                them is the one the regrid produces, the rest are coarsened.
            cells (Mapping[int, np.ndarray] | None): Which cells each level
                holds, from the regridder's `covered_cells()`. A regional
                source's pyramid covers only part of a level, and the group
                has to be created with exactly the cells its writes will
                carry. Defaults to the full level, which is what a global
                source covers.

        Raises:
            ValueError: If a group already holds timestamps after `times`,
                which would need inserting rather than appending.
        """
        wanted = sorted(levels)
        for level in wanted:
            group = level_group(level)
            attrs: dict[str, object] = {
                "healpix_level": level,
                "healpix_order": HEALPIX_ORDER,
            }
            # Where the level's values come from: the finest is the remap itself,
            # each coarser one the mean of its four children one level up. Same
            # attribute grid-doctor sets on a coarsened dataset.
            if level < wanted[-1]:
                attrs["grid_doctor_coarsened_from_level"] = level + 1
            axis = xr.Dataset(coords={"time": times}, attrs=attrs)
            if self._group_exists(session, group):
                self._extend_time_axis(session, group, self._open(session, group), axis)
                continue
            level_cells = None if cells is None else cells[level]
            self._cell_coords(level, axis, level_cells).to_zarr(
                session.store, group=group, mode="a"
            )
            logger.info(
                f"{group}: reserved {times.size} timesteps over "
                f"{12 * 4**level if level_cells is None else level_cells.size} cells."
            )

    @staticmethod
    def _cell_coords(
        level: int, ds: xr.Dataset, cells: np.ndarray | None = None
    ) -> xr.Dataset:
        """Attach HEALPix cell coordinates for `cells` to `ds`.

        `latitude`, `longitude` and `crs` follow from the cell IDs alone, so
        grid-doctor computes them without any regridded data. Its
        `grid_doctor_sparse` marker is kept only when the cells really are a
        subset of the level.

        Args:
            level (int): HEALPix level.
            ds (xr.Dataset): Dataset to attach them to.
            cells (np.ndarray | None): The level's cell IDs, ascending.
                Defaults to every cell of the level.

        Returns:
            xr.Dataset: `ds` with the four coordinates and the level's attrs.
        """
        # Imported here, not at module scope: everything else in this module
        # writes Zarr and runs without grid-doctor installed, which keeps the
        # store's own tests runnable outside the regrid environment.
        import grid_doctor as gd

        full = 12 * 4**level
        if cells is None:
            cells = np.arange(full, dtype=np.int64)
        # The "cell" coordinate gives the dimension its size, which
        # attach_cell_coords checks before replacing it with the same values.
        result = gd.attach_cell_coords(
            ds.assign_coords(cell=cells), cells, level=level, attrs=ds.attrs
        )
        if cells.size == full:
            result.attrs.pop("grid_doctor_sparse", None)
        return result

    @staticmethod
    def _open(session: SessionLike, group: str) -> xr.Dataset:
        """Open one level's group as it currently stands in `session`.

        Args:
            session (SessionLike): Session or fork to read through.
            group (str): Group name from `level_group()`.

        Returns:
            xr.Dataset: The group, lazily.
        """
        return xr.open_zarr(session.store, group=group)

    def _reserve_level(
        self,
        session: SessionLike,
        group: str,
        ds: xr.Dataset,
        task: tuple,
        encoding: dict | None,
        chunk: int,
    ) -> _LevelPlan:
        """Reserve this variable's range in one level's group.

        The group itself, its cell coordinates and its time axis already exist:
        `reserve_levels()` wrote them in the coordinator, because two forks
        creating the same array cannot be merged. What a fork may create is the
        variable's own array, whose path no other task writes.

        Args:
            session (SessionLike): Session or fork to write through.
            group (str): Group name from `level_group()`.
            ds (xr.Dataset): Single-variable Dataset, already normalized and
                snapped.
            task (tuple): Task identifier, for logging and errors.
            encoding (dict | None): Packing for the variable, merged with this
                writer's compression.
            chunk (int): Timesteps per Zarr chunk.

        Returns:
            _LevelPlan: Which group and offset the values go to.
        """
        (variable,) = ds.data_vars
        var_encoding: dict = {**(encoding or {}), "compressors": self.compressors}
        var_encoding["chunks"] = self._chunk_shape(ds[variable], var_encoding, chunk)
        # Reserved chunks are never written, so a packed variable's gaps read
        # back as Zarr's own fill (0, a real measurement) unless it is told
        # which value stands for "missing". Floats already default to NaN.
        if "_FillValue" in var_encoding:
            var_encoding.setdefault("fill_value", var_encoding["_FillValue"])
        zarr_encoding = {variable: var_encoding}

        existing = self._open(session, group)
        self._validate_consistency(group, ds, existing=existing)
        ds = self._align_vertical_dims(ds, existing, group)
        existing = self._extend_time_axis(session, group, existing, ds, task)

        if variable not in existing.data_vars:
            logger.info(f"{group}: adding new variable '{variable}' for {task}...")
            # Spans the group's full axis so every variable shares one "time",
            # NaN for the months this one has no data for.
            self._reserve(session, group, ds, existing["time"], zarr_encoding, chunk)
            existing = self._open(session, group)

        start = self._region_start(group, ds, variable, existing, task)
        return _LevelPlan(group, ds, variable, start)

    def _normalize_dim_order(self, ds: xr.Dataset) -> xr.Dataset:
        """Enforce the contract's dimension order: time, vertical dim, cell.

        Applies to whichever of `_VERTICAL_DIMS` a variable has, or none.

        Args:
            ds (xr.Dataset): Dataset about to be written.

        Returns:
            xr.Dataset: Same data, with every variable's dims reordered.
        """
        return ds.transpose("time", *_VERTICAL_DIMS, "cell", missing_dims="ignore")

    def _snap_to_lattice(self, ds: xr.Dataset, step: float | None) -> xr.Dataset:
        """Round values onto the source's own precision lattice.

        `round(x / step) * step`, exact in float32 for the power-of-two steps
        every source uses. The error is at most half a step, so the result
        stays within what the source itself could represent.

        Args:
            ds (xr.Dataset): Dataset about to be written.
            step (float | None): Source precision step; None leaves `ds`
                untouched.

        Returns:
            xr.Dataset: Same data, snapped onto the lattice.
        """
        if not step:
            return ds
        # Dataset attrs carry healpix_level/order for _validate_consistency(),
        # variable attrs carry units and cell_methods.
        with xr.set_options(keep_attrs=True):
            return (ds / step).round() * step

    def _chunk_shape(
        self, da: xr.DataArray, encoding: dict, time_chunk: int
    ) -> tuple[int, ...]:
        """Return a chunk shape bounded by `_TARGET_CHUNK_BYTES`.

        Keeps vertical levels whole (there are few, and they are usually read
        together) and splits "cell" to fit the remaining budget, sized from
        the encoded dtype the codec actually sees, and never wider than
        `_MAX_CELLS_PER_CHUNK`.

        Args:
            da (xr.DataArray): The variable about to be written, in the
                contract's dimension order.
            encoding (dict): That variable's encoding, read for its "dtype".
            time_chunk (int): Timesteps per chunk, from `_block_timesteps()`.

        Returns:
            tuple[int, ...]: Chunk size per dimension, in `da.dims` order.
        """
        itemsize = np.dtype(encoding.get("dtype", da.dtype)).itemsize
        sizes = dict(da.sizes)
        time_chunk = min(time_chunk, sizes.get("time", 1))

        vertical = 1
        for dim, size in sizes.items():
            if dim not in ("time", "cell"):
                vertical *= size

        budget = _TARGET_CHUNK_BYTES // (itemsize * time_chunk * vertical)
        cell_chunk = max(1, min(budget, _MAX_CELLS_PER_CHUNK, sizes.get("cell", 1)))

        return tuple(
            time_chunk if dim == "time" else cell_chunk if dim == "cell" else sizes[dim]
            for dim in da.dims
        )

    def _block_timesteps(self, pyramid: dict[int, xr.Dataset]) -> tuple[int, int]:
        """Return the Zarr time chunk and how many timesteps to write at a time.

        One block of every level is in memory at once, so it is sized to keep
        that under `block_bytes` -- a whole month of a 3D global variable is
        hundreds of GB. A block holds a whole number of the incoming dask
        chunks, so each source chunk is read once and regions stay aligned
        with the chunks written here.

        Args:
            pyramid (dict[int, xr.Dataset]): The pyramid about to be written.

        Returns:
            tuple[int, int]: (timesteps per Zarr chunk, timesteps per block).
        """
        per_step = sum(bytes_per_timestep(ds) for ds in pyramid.values())
        incoming = max(
            (
                max(da.chunksizes.get("time", (0,)))
                for ds in pyramid.values()
                for da in ds.data_vars.values()
            ),
            default=0,
        )
        budget = max(1, int(self.block_bytes // max(per_step, 1)))
        # An eagerly computed pyramid (the regional path) has no chunks to
        # follow, so the contract's own time chunk applies.
        unit = min(incoming or TIME_CHUNK, TIME_CHUNK, budget)
        # The budget covers what is written; the source feeding a block costs
        # memory too, and dwarfs it where the target is much coarser than the
        # source (a regional pyramid's compact levels).
        chunks = max(1, min(budget // unit, _MAX_CHUNKS_PER_BLOCK))
        return unit, unit * chunks

    def _reserve(
        self,
        session: SessionLike,
        group: str,
        ds: xr.Dataset,
        times: xr.DataArray,
        encoding: dict,
        chunk: int,
    ) -> None:
        """Write the variable's schema and coordinates over `times`, all NaN.

        The NaN array is built chunked and lazily, so the array's metadata is
        written without computing any regridded value or holding the variable
        in memory; `_fill_blocks()` fills the chunks afterwards.

        Args:
            session (SessionLike): Session or fork to write through.
            group (str): Group name from `level_group()`.
            ds (xr.Dataset): Incoming Dataset for one variable.
            times (xr.DataArray): Time axis the variable should span.
            encoding (dict): Zarr encoding for that variable.
            chunk (int): Timesteps per chunk, from `_block_timesteps()`.
        """
        (variable,) = ds.data_vars
        da = ds[variable]
        rest = {d: s for d, s in da.sizes.items() if d != "time"}
        blank = dask.array.full(
            (times.size, *rest.values()),
            np.nan,
            dtype=da.dtype,
            chunks=(chunk, *rest.values()),
        )
        template = xr.Dataset(
            {variable: (("time", *rest), blank, da.attrs)},
            # Coordinates along time describe the incoming slice, not the span
            # being reserved, so only the others carry over.
            coords={
                **{k: v for k, v in ds.coords.items() if "time" not in v.dims},
                "time": times,
            },
            attrs=ds.attrs,
        )
        # compute=False writes the array's metadata and coordinates but no data
        # chunks. Chunks nothing has filled yet are absent and read back as the
        # fill value, so materializing NaN over the reserved span would cost
        # minutes per variable and change nothing.
        template.to_zarr(
            session.store,
            group=group,
            mode="a",
            encoding=encoding,
            compute=False,
        )

    def _extend_time_axis(
        self,
        session: SessionLike,
        group: str,
        existing: xr.Dataset,
        ds: xr.Dataset,
        task: tuple = ("reserve",),
    ) -> xr.Dataset:
        """Grow the group's shared time axis to cover `ds`'s new timestamps.

        "time" is one dimension shared by every variable in a group, so all of
        them are extended together here (NaN over the new range) and the real
        values are filled in per variable afterwards. Since it is shared, only
        the coordinator may extend it; `reserve_levels()` covers the whole run
        up front, so a worker never has to.

        Args:
            session (SessionLike): The coordinator's writable session.
            group (str): Group name from `level_group()`.
            existing (xr.Dataset): The group's current contents.
            ds (xr.Dataset): Incoming Dataset for one variable.
            task (tuple): Task identifier, for logging and errors.

        Returns:
            xr.Dataset: The group's contents, re-opened if it was extended.

        Raises:
            ValueError: If the new timestamps aren't on the group's axis, or
                start before its last one, either of which would need
                inserting rather than extending; or if a fork would have to
                extend the axis.
        """
        existing_times = pd.Index(existing["time"].values)
        incoming_times = pd.Index(ds["time"].values)
        new_times = incoming_times.difference(existing_times)
        if new_times.empty:
            return existing

        if len(existing_times) and new_times.min() < existing_times.max():
            # Starting after the group's first stamp means these sit between
            # the group's, not before them -- a source whose clock isn't the
            # one `expected_times()` reserved reads as "out of order" otherwise.
            if new_times.min() > existing_times.min():
                raise ValueError(
                    f"'{group}', task {task}: timestamps {new_times.min()}.."
                    f"{new_times.max()} fall within the group's range "
                    f"({existing_times.min()}..{existing_times.max()}) but aren't on "
                    "its axis. Either this source doesn't stamp on the clock "
                    "`expected_times()` reserved for it, or this month was never "
                    "reserved."
                )
            raise ValueError(
                f"'{group}', task {task}: new timestamps start at "
                f"{new_times.min()}, before the group's last ({existing_times.max()}). "
                "Timestamps can only be added after the group's existing range -- "
                "regrid months in chronological order."
            )

        if isinstance(session, ic.ForkSession):
            raise ValueError(
                f"'{group}', task {task}: the shared time axis would have to grow by "
                f"{len(new_times)} step(s), which only the coordinator may do. "
                "`reserve_levels()` was not called for this month."
            )

        logger.info(
            f"{group}: extending shared time axis by {len(new_times)} step(s) "
            f"for task {task}..."
        )
        self._blank_extension(existing, new_times).to_zarr(
            session.store,
            group=group,
            mode="a",
            append_dim="time",
            compute=False,
        )
        return self._open(session, group)

    @staticmethod
    def _blank_extension(existing: xr.Dataset, times: pd.Index) -> xr.Dataset:
        """Return every time-bearing variable of `existing` as NaN over `times`.

        Built lazily and chunked, like `_reserve()`: `reindex()` would hand
        back NumPy instead, one full array per variable, which for a store
        holding several variables at a fine level is tens of GB before a
        single byte is written.

        Args:
            existing (xr.Dataset): The store's current contents.
            times (pd.Index): Timestamps to extend the store by.

        Returns:
            xr.Dataset: One lazy all-NaN variable per time-bearing variable
                of `existing`, spanning `times`.
        """
        blanks: dict[Hashable, tuple] = {}
        for name, da in existing.data_vars.items():
            if "time" not in da.dims:
                continue
            rest = {dim: size for dim, size in da.sizes.items() if dim != "time"}
            shape = (times.size, *rest.values())
            blanks[name] = (
                ("time", *rest),
                dask.array.full(
                    shape,
                    np.nan,
                    dtype=da.dtype,
                    chunks=da.encoding.get("chunks") or shape,
                ),
                da.attrs,
            )
        # attrs carried over: writing this template is a group-level write,
        # and an empty set would clear the store's healpix_level/order.
        return xr.Dataset(blanks, coords={"time": times}, attrs=existing.attrs)

    def _region_start(
        self,
        group: str,
        ds: xr.Dataset,
        variable: Hashable,
        existing: xr.Dataset,
        task: tuple,
    ) -> int:
        """Return the index on the group's time axis `ds` begins at.

        Args:
            group (str): Group name from `level_group()`.
            ds (xr.Dataset): Incoming Dataset for one variable.
            variable (Hashable): The variable being written.
            existing (xr.Dataset): The group's contents, time axis already
                covering `ds`.
            task (tuple): Task identifier, for errors.

        Returns:
            int: Index of `ds`'s first timestamp on the group's time axis.

        Raises:
            ValueError: If the incoming timestamps aren't a contiguous run in
                the group.
        """
        store_times = pd.Index(existing["time"].values)
        positions = store_times.get_indexer(pd.Index(ds["time"].values))
        start, stop = int(positions.min()), int(positions.max()) + 1
        if stop - start != len(positions):
            raise ValueError(
                f"'{group}', task {task}: '{variable}' timestamps aren't a contiguous "
                "run in the group, so they can't be written as one region."
            )

        written = existing[variable].isel(time=slice(start, stop))
        if bool(written.notnull().any()):
            # Overwritten rather than refused: a key only reaches here when the
            # checkpoint doesn't hold it, which means the run that wrote this
            # died before finishing it. Rewriting the month is what fixes it.
            logger.warning(
                f"'{group}', task {task}: '{variable}' already holds data for "
                f"{store_times[start]}..{store_times[stop - 1]}, left by a run that "
                "never recorded the task. Overwriting it."
            )
        return start

    def _fill_blocks(
        self, session: SessionLike, plans: list[_LevelPlan], block: int, task: tuple
    ) -> None:
        """Fill every level's reserved region, one time block at a time.

        Each block is computed for all levels in one `dask.compute()` call,
        since the coarser levels derive from the finer ones. Every block is
        materialized before it is written, so the write itself is plain NumPy
        and needs no distributed-write machinery on the session.

        Args:
            session (SessionLike): Session or fork to write through.
            plans (list[_LevelPlan]): One plan per level, from
                `_reserve_level()`.
            block (int): Timesteps per block, from `_block_timesteps()`.
            task (tuple): Task identifier, for the progress bar.
        """
        steps = plans[0].ds.sizes["time"]
        # region= writes the data variable alone: the group owns every
        # coordinate already, and xarray rejects ones without the region dim.
        slabs = [p.ds[[p.variable]].drop_vars(p.ds[[p.variable]].coords) for p in plans]
        for t0 in tqdm(range(0, steps, block), desc=f"Writing {task}", unit="block"):
            stop = min(t0 + block, steps)
            computed = dask.compute(*[s.isel(time=slice(t0, stop)) for s in slabs])
            for plan, done in zip(plans, computed):
                done.to_zarr(
                    session.store,
                    group=plan.group,
                    region={"time": slice(plan.start + t0, plan.start + stop)},
                )

    def _align_vertical_dims(
        self, ds: xr.Dataset, existing: xr.Dataset, group: str
    ) -> xr.Dataset:
        """Rename `ds`'s vertical dims onto the group's matching coordinates.

        Args:
            ds (xr.Dataset): Incoming Dataset, in the regridder's own base
                dimension names.
            existing (xr.Dataset): The group's current contents.
            group (str): Group name from `level_group()`, for logging.

        Returns:
            xr.Dataset: Same data, with each vertical dim renamed to the
                coordinate it belongs on.
        """
        renames = {}
        for base in _VERTICAL_DIMS:
            if base not in ds.sizes:
                continue
            resolved = self._resolve_vertical_dim(base, ds[base].values, existing)
            if resolved != base:
                renames[base] = resolved
                if resolved not in existing.sizes:
                    logger.info(
                        f"{group}: level set {ds[base].values.tolist()} differs "
                        f"from the group's '{base}'; adding '{resolved}'."
                    )
        return ds.rename(renames) if renames else ds

    def _resolve_vertical_dim(
        self, base: str, values: np.ndarray, existing: xr.Dataset
    ) -> str:
        """Return the store dimension name one variable's vertical levels belong on.

        A store holds a single coordinate array per dimension name, so
        variables whose level sets differ can't share one. Variables with
        identical levels share a coordinate; otherwise the first free numbered
        sibling is used.

        Args:
            base (str): Base dimension name, e.g. "level".
            values (np.ndarray): The incoming variable's level values.
            existing (xr.Dataset): The store's current contents.

        Returns:
            str: "<base>" if free or matching, else "<base>_<n>".
        """
        suffix = 0
        while True:
            candidate = base if suffix == 0 else f"{base}_{suffix}"
            if candidate not in existing.sizes:
                return candidate
            if candidate in existing.coords and np.array_equal(
                existing[candidate].values, values
            ):
                return candidate
            suffix += 1

    @staticmethod
    def _group_exists(session: SessionLike, group: str) -> bool:
        """Whether one level's group has already been created.

        Args:
            session (SessionLike): Session or fork to read through.
            group (str): Group name from `level_group()`.

        Returns:
            bool: True if the group is in the repository.
        """
        try:
            root = zarr.open_group(session.store, mode="r")
        except GroupNotFoundError:
            return False  # a repository nothing has been written to yet
        return group in root

    def _validate_consistency(
        self, group: str, ds: xr.Dataset, existing: xr.Dataset
    ) -> None:
        """Validate an incoming Dataset's HEALPix attrs against an existing group.

        Args:
            group (str): Group name from `level_group()`, for the error message.
            ds (xr.Dataset): Incoming Dataset about to be written.
            existing (xr.Dataset): The group's current contents, already
                opened by the caller.

        Raises:
            ValueError: If `healpix_level` or `healpix_order` don't match.
        """
        for attr in ("healpix_level", "healpix_order"):
            existing_value = existing.attrs.get(attr)
            new_value = ds.attrs.get(attr)
            if existing_value != new_value:
                raise ValueError(
                    f"'{attr}' mismatch for group '{group}': the group has "
                    f"{existing_value!r}, incoming data has {new_value!r}."
                )
