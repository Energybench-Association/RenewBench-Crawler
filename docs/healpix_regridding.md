# HEALPix Regridding

## 1. Preface

Every weather model writes its output on its own grid. ERA5 is a regular latitude–longitude raster. BARRA2 is a finer lat–lon raster covering only Australia. ICON-DREAM is an unstructured mesh of ~3 million triangles with no rows or columns at all. Comparing them, or feeding them to one model, means resampling all of them onto **one shared grid**.

That target is **HEALPix**: 12 base quadrilaterals covering the sphere, each recursively subdivided into 4. Level *N* has `12 · 4^N` cells, and **every cell has exactly the same area**. An average over cells therefore needs no `cos(latitude)` weighting.

We store a **pyramid**: the same field at several levels, as one Icechunk repository per (model, resolution) with one group per level, `level_0` to `level_N`. In `nested` ordering the 4 children of a cell are contiguous, so coarsening a global source is `reshape(-1, 4).mean(axis=1)`. Level 9 is ~3 M cells, level 5 is ~12 k cells. A level's resolution is quoted as the square root of its cell area, 13 km at level 9 and 204 km at level 5. That number is not an edge length: on the sphere a cell is a curved quadrilateral whose shape depends on where it sits, and only its area is the same everywhere. At level 5 the east–west diagonal measures 313 km at the equator against 266 km north–south, and 233 km against 373 km at 41.8°, where the polar part of the projection begins.

Regional sources (BARRA2, ICON-DREAM EU) cover part of the sphere, and their pyramid holds only the cells their domain touches: 140,594 of level 8's 786,432 for BARRA2 R2. Array position is then not the cell ID, coarsening groups by cell value instead of by position (`rbc/weather/regridding/regional.py`), and a reader maps cell IDs to positions through the group's `cell` coordinate.

**A parent averages whatever children carry a value** (`MIN_VALID_FRACTION`, on both paths). At the edge of a regional domain, and under terrain for a pressure level, some children have no value, and a cell whose children are all missing is itself missing. Reading this needs care: a coarse cell at the domain edge is the average of the part the source covers, not of the whole cell. The alternative, the library's default of requiring half the children, erodes the coarse levels from the edge inward: measured on BARRA2 R2's January 2025, it left half of level 0 empty, which defeats `min_level` as the level every source can be compared on.

## 2. The environment

The rest of this repository installs with `pip` into a virtualenv. The regridding needs a conda environment in addition to that.

### 2.1 Why conda is required

The weights of section 5 are computed by ESMF, a compiled Fortran library. ESMF and its `esmpy` bindings are not published on PyPI in any version, so pip cannot install them. The GRIB reader has a milder version of the same problem: `cfgrib` needs the ecCodes C library, and on a cluster it is more reliable to take the library and its bindings from one package manager than to combine a pip wheel's bundled copy with whatever the system provides.

So the regridding runs in a conda-forge environment, created with micromamba. Micromamba is a single static binary, needs no base environment, and installs everything under `$HOME`, which is all a login node normally permits.

The environment is only needed to run a regrid. The unit tests under `tests/weather/regridding/` never generate weights, so they run on `pip install ".[regrid]"` alone, which is what CI does, and everything up to `_get_weights()` imports without ESMF present.

### 2.2 Installing micromamba

Fetch the binary and put it where the batch script expects it:

```bash
mkdir -p "$HOME/.local/bin"
curl -Ls https://micro.mamba.pm/api/micromamba/linux-64/latest \
  | tar -xj --strip-components=1 -C "$HOME/.local/bin" bin/micromamba
```

`MAMBA_ROOT_PREFIX` is the directory the environments are installed into:

```bash
export MAMBA_ROOT_PREFIX="$HOME/micromamba"
eval "$("$HOME/.local/bin/micromamba" shell hook -s bash)"
```

A conda environment is tens of thousands of small files. If `$HOME` has an inode quota, point `MAMBA_ROOT_PREFIX` at a work filesystem instead and change the matching line in the batch script.

### 2.3 Creating the `healpix` environment

From the repository root:

```bash
micromamba create -f environment_healpix.yml
micromamba activate healpix
pip install -e ".[regrid]"
```

[`environment_healpix.yml`](../environment_healpix.yml) holds every dependency with a compiled component; the `regrid` extra in `pyproject.toml` holds the pure-Python ones, including `grid-doctor` and `rbc` itself. pip treats the conda-installed packages as already satisfied and leaves them alone.

`conda env create -f environment_healpix.yml` works too. It needs the `- nodefaults` entry in the file's channels, because conda otherwise adds its own `defaults` channels and `conda env create` takes neither `--override-channels` nor `-c` on the command line. micromamba never adds them.

The `esmf=*=mpi_openmpi_*` pin selects a build variant rather than a version. esmpy's variants are matched to esmf's, so an unpinned pair can resolve to an MPI build of one and a serial build of the other, which then fail to load together. On a machine without MPI, use `esmf=*=nompi_*` for both.

Check the result:

```bash
python -c "import esmpy, grid_doctor; print(esmpy.__version__)"
```

### 2.4 Activation inside a batch job

This is what the environment block of [`healpix_process_lsdf.sbatch`](../scripts/weather/healpix_process_lsdf.sbatch) does:

```bash
module purge
export MAMBA_ROOT_PREFIX="$HOME/micromamba"
eval "$("$HOME/.local/bin/micromamba" shell hook -s bash)"
micromamba activate "${CONDA_ENV:-healpix}"
```

`module purge` comes first because the cluster's MPI and HDF5 modules are a second copy of libraries the environment already contains, and the linker may resolve against either of them.

A Slurm job runs a non-interactive shell, which never reads `.bashrc`, so the shell function that `micromamba activate` needs does not exist yet; `shell hook` defines it. `MAMBA_ROOT_PREFIX` has to be exported before the hook, because the hook reads it at that point.

Two failure modes: `micromamba: command not found`, because the binary is not on a non-interactive `PATH` and has to be called by absolute path as above; or `activate` reporting success while `python` stays the system one, because the hook is missing or ran before the prefix was set. Both only become visible in the job's `.err` file after the job has started.

## 3. The pipeline

```mermaid
flowchart TD
    A["Raw files on disk<br/>GRIB2 or NetCDF, one month per file"] --> B["_load_source_chunk<br/>open one variable, lazily"]
    B --> C["Source-specific cleanup<br/>rename to canonical names,<br/>fix the time axis"]
    C --> D["_chunk_along_time<br/>group timesteps into memory-sized chunks"]
    D --> E["_get_weights<br/>cached ESMF sparse matrix, file-locked"]
    E --> F{"Global or regional?"}
    F -->|global| G["grid_doctor.create_healpix_pyramid"]
    F -->|regional| H["build_regional_healpix_pyramid<br/>compact cells only"]
    G --> I["Lazy pyramid: level max .. min<br/>nothing computed yet"]
    H --> I
    I --> J["reserve: create arrays + coords<br/>metadata only, no data"]
    J --> K["fill: one time block at a time<br/>compute -> quantize -> compress -> write region"]
    K --> L["mark_done in status.pickle"]
```

Two properties of this graph matter for the rest of the document:

- **Everything up to `fill` is lazy.** The pyramid is a Dask graph.
- **The unit of work is one `(year, month, variable)` key.** That is what a worker process gets, what succeeds or fails atomically, and what the checkpoint records.

## 4. The input side: GRIB

GRIB is a record format: a file is a concatenation of self-describing messages, one per (variable, level, timestep). Each message carries its own header and its own compressed payload, so there is no global index to find "temperature at level 500 at 06:00"; a reader has to walk the file. `cfgrib` solves this by writing a sidecar `.idx`.

### The two helpers in `grib.py`

`flatten_forecast_dims()`: weather models (including reanalysis models) produce *forecast runs*. A message is stamped with an initialization time plus a lead time ("the 00:00 run, 3 hours ahead"). cfgrib surfaces that as two dimensions, `time × step`. We want the physical timestamp, so the function collapses the pair into **valid time** = init + step and reindexes onto it.

`grib_quantization_step()`: GRIB doesn't store floats. It stores integers plus a per-message recipe:

```
value = (reference + packed_int · 2^E) / 10^D
```

so the representable values form a **lattice** with spacing `2^E / 10^D`. The function reads `binaryScaleFactor` and `decimalScaleFactor` from the headers and returns the finest spacing in the file. That spacing is used again in section 7, where it determines how well the output compresses.

## 5. The regrid itself

Resampling is a sparse matrix multiply. ESMF (Earth System Modeling Framework) computes, once per (source grid, target level), a matrix of area-overlap weights; applying it is `output = W · input`. Building it is expensive, so it's cached as a NetCDF file.

That cache is shared state, so `_get_weights()` builds it under a lock. The lock is a **directory**: `mkdir` either succeeds or fails, atomically, even on a network filesystem.

Regional sources (`regional.py`) take a separate path. The upstream library sizes its output array as `max(row_index) + 1`, which for a regional domain means a global-sized array that is ~94 % zero padding. The local version builds the sparse matrix itself over just the referenced cells.

Runtime split, measured on one block of a 10-level ICON variable: GRIB decode 47 %, regrid 48 %, write 5.8 %.

## 6. The time axis

One group per (model, resolution, level) holds *all* variables, and they **share a single `time` dimension**. The rest of this section follows from that.

### 6.1 Normalizing the time stamps

Different variables are stamped differently even within one product. Instantaneous fields ("time: point") sit on the hour: `01:00`. Hourly means and maxima are labeled at the **center of their interval**: `00:30`. Both conventions are physically sensible, but the two sets of stamps cannot share one axis as they come.

So each source normalizes onto one clock before writing. BARRA2 floors every stamp onto the model's own step:

```python
exact = ds["time"].dt.round("1s")
return ds.assign_coords(time=exact.dt.floor(self.time_freq))
```

The step comes from the source's configured resolution rather than from the file's `cell_methods` attribute, which BARRA2 writes as `interval: 1 hour` in some years and `interval: 1H` in others.

### 6.2 Why the `round("1s")` is there

BARRA2 stores time as **float days since 1949-12-01**. A 20-minute step is `1/72` of a day, which is not representable in binary floating point. Decoded stamps therefore land up to ~256 ns off:

```
00:20:00.000000256    # fine
00:19:59.999999744    # floors to 00:00, a whole step early
```

Flooring a value a nanosecond below a bin edge drops it into the previous bin. Without the rounding, one January of the 20-minute product yields 248 duplicate stamps and 247 forty-minute gaps, and the write fails. Rounding to the nearest second first erases decode noise (which is sub-microsecond) without touching real stamps (which are whole minutes). Measured: hourly and half-hourly stamps survive the same encoding exactly; only the 20-minute product is affected.

More generally, binning a float-decoded quantity is unsafe at the bin boundaries. Round to the resolution the source actually has before flooring.

### 6.3 Reserve first, then fill

A run creates the full time axis and the cell coordinates for every level *before* any worker starts, then workers only ever fill regions of it. The coordinator does that, never a worker: two forked sessions that create the same array cannot be merged.

The reason is that **Zarr can only grow an array at the end.** Arrays are chunked by index: chunk *k* holds elements `[k·C, (k+1)·C)`. Appending adds new chunk files and bumps the shape, which costs O(new data). Prepending shifts every existing element's index, which invalidates the boundaries of *every chunk of every variable* in the store: a full rewrite, and not atomic.

So if workers ran unordered and one reached February first, the axis would start in February and January could never be added. Reserving up front removes the ordering constraint entirely: months can be written in any order, by any worker, because every slot already exists. It also removes a coordination point: after the reserve, workers touch only their own arrays.

Reserving is nearly free because of two Zarr properties:

- `to_zarr(compute=False)` writes schema and coordinates but **no data chunks** (1.81 s → 0.02 s per level).
- With `write_empty_chunks=False`, a chunk equal to the fill value isn't stored at all. Unwritten time ranges occupy no space; reserving a whole year costs ~0.3 %.

One consequence: for an integer-packed variable the Zarr `fill_value` must be set explicitly from `_FillValue`. Otherwise unwritten gaps read back as `0`, a plausible-looking measurement rather than "missing".

### 6.4 Why a variable can't be added before the store's first stamp

This is the same mechanism seen from the other side. A new variable gets an array spanning the store's **entire existing axis** (NaN where it has no data), so all variables stay aligned on one index. If it also carried data *earlier* than the store's first stamp, the axis itself would have to grow at the front, the prepend that Zarr can't do. Hence the refusal. The error message distinguishes two cases that look identical to the index lookup:

- stamps *before* the store's range → genuinely out of order, regrid chronologically;
- stamps *inside* the range but not on it → wrong clock, as in §6.1.

Icechunk versions chunk manifests instead of mutating a directory, so "insert earlier data" is a manifest rewrite rather than a data rewrite. `Session.shift_array()` can do it in chunk units. The writer does not use it: the reserve above makes it unnecessary, and the refusal stays as a guard against a wrong clock.

Manifests are per array, and without splitting every commit rewrites the whole manifest of each array it touches, so a run's manifest bytes grow with the square of its months. `repository_config()` splits them along `time`, 31 time chunks each, which is a month of hourly data. Measured over twelve monthly commits: 46,005 bytes with splitting against 145,310 without, and the gap widens with every further month.

## 7. Compression, and what "lossless" means here

### 7.1 Loss that happens before storage

The regrid is lossy, unavoidably. An area-weighted average of source cells produces values that were never in the source. The rest of this section is about how faithfully that result is stored; it is not a claim that the pyramid equals the original field.

### 7.2 Snapping back onto the source's lattice

From §4 we know GRIB values live on a lattice of spacing `2^E / 10^D`. Averaging produces arbitrary float64 between lattice points: mantissa bits that carry no information the source ever had, and that compress badly, because every value then differs in its low bytes.

`_snap_to_lattice()` rounds back: `round(x / step) * step`. Every source uses power-of-two steps, so this is exact in float32. The error is at most half a step, which is within what the source itself could represent. The digits that are dropped were produced by the averaging and were never present in the source.

### 7.3 The codec pipeline

Two stages, neither of which is worth much alone. Measured on real data:

| pipeline | ratio |
|---|---|
| shuffle only | 1.00× |
| zlib only | 1.48 – 1.69× |
| shuffle + zlib | 2.04 – 2.30× |

**Shuffle** is a byte-plane transpose: for an array of 4-byte values it stores all byte-0s, then all byte-1s, and so on. Being a permutation, it compresses nothing on its own, but it puts similar bytes next to each other. The byte statistics show why that helps: in BARRA2's packed int32, byte 3 is **100 % zero**; in ERA5 float32, byte 3 takes exactly **one** distinct value across the whole array (constant exponent range), and byte 0 takes four (the lattice quantization of §7.2). Interleaved, those runs are invisible to zlib; shuffled, they collapse to almost nothing.

It is the same idea as columnar storage: group by field before compressing.

### 7.4 What is lossless and what is not

- **Codecs (shuffle + zlib/zstd): lossless.** Bit-exact round trip.
- **dtype/packing: lossy relative to float64, exact relative to the source.** BARRA2 is re-packed with the file's *own* `scale_factor`/`add_offset`, so the stored values are the ones BARRA2 itself could express. ERA5 and ICON go to float32 after lattice snapping, which is exact for their step sizes.
- **Lattice snapping: bounded**, error ≤ half a source quantum.

In summary, storage is lossless with respect to the regridded field at the source's own precision. The information loss sits in the regrid itself, which is the point of the exercise, and in the choice not to keep digits the instrument never measured.

### 7.5 Chunking is part of compression

Chunks are the unit of both compression and I/O: a reader pays for whole chunks. The layout keeps vertical levels whole (there are few and they're read together), uses 24 timesteps per chunk, and bounds the `cell` dimension two ways: by a budget of ~64 MiB uncompressed per chunk, and by a hard cap of 16,384 cells. 24 divides every real month length (hourly months are multiples of 24, 20-minute months of 72), so a month written as one region starts on a chunk boundary and no read-modify-write is needed.

The cap is what makes regional and point queries affordable. From level 8 upwards the byte budget alone would make a chunk about 700,000 cells wide, and a query for one site then reads the whole chunk. Ten years over Germany at level 9 is 228 GiB that way, against 10.7 GiB at 16,384 cells. 16,384 is 4^7, so a chunk covers exactly one level-(N−7) parent cell and a disc query touches as few chunks as the pyramid allows.

Narrowing costs nothing. Measured on BARRA2 R2, January 2025, 744 timesteps, levels 0 to 9, for temperature, wind and precipitation, 16,384 cells per chunk stores the same bytes as 560,472 (within 0.4 %) and writes about 20 % faster. A smooth field in nested ordering has its redundancy within a few thousand neighbouring cells, so zlib with shuffle finds as much in the narrow window as in the wide one.

## 8. Parallelism and resume

- **Manager/worker.** One process owns the checkpoint and hands out keys; `ProcessPoolExecutor` + `as_completed` acts as the work queue, so a short 2-D variable never queues behind a long 3-D one.
- **Single writer.** Only the manager writes `status.pickle`, and only after a worker's write returns. A worker that dies mid-write leaves its key unfinished, and a rerun redoes it, because writes are idempotent (same input, same output, same region).
- **Forks instead of locks.** Each worker writes through a fork of the manager's session and returns it to be merged; only the manager commits, once per month. Two forks on the same chunk are not an error, the last merged one wins, which is why a worker owns its own variable. Shared arrays are created before the forks exist (§6.3), because creating the same array in two forks cannot be merged. One job at a time per repository.
- **One failure doesn't strand the run.** A raising future is caught per task, logged with its key, and the other results still get recorded. If it escapes the `with` block instead, the pool's shutdown drains every queued task before the exception surfaces, and nothing is checkpointed for as long as that takes.

## 9. Running it

With the `healpix` environment of §2 active, one source at a time:

```bash
python -m scripts.weather.healpix_process \
    --release v0.1.0 \
    --sources barra2_r2 \
    --workers 12 \
    -o block_memory_mb=8192 \
    -y 2010
```

`--release` is required and names the release the run writes: it tags every repository the run completes and suffixes the STAC Collection (§10). A release that is already tagged writes nothing, so raise it for new data.

Without `-m` the run does every month of `-y`, and without `-v` it regrids whatever it finds on disk for each month. Size `--workers` against `block_memory_mb` rather than against core count: each worker carries its own block budget, roughly 20 GB peak at 8192.

`--dry-run` resolves tasks and weights without writing, `--no-resume` ignores the checkpoint and redoes every task of the selection, and `--no-publish` keeps the release local (§10).

A dry run also checks the selection itself. A release needs every month it was asked for, so a selected month without raw data blocks it at the very end of a real run. Which failure that is depends on how the run was asked:

- Without `-v` the month yields no key at all, and the dry run names it and exits non-zero. A real run names it too, before it writes anything, then writes what it can and still refuses the release at the end (§10).
- With `-v` the key exists whether its file does or not, and the dry run opens every key's input, so a missing file surfaces as a `FileNotFoundError` naming the path.

Per-source levels come from the config and are overridden like any other value, e.g. `-o healpix_min_level=5 -o healpix_max_level.era5_global=7`.

A key the schemas do not have aborts the run before anything is read, naming the key and listing the accepted ones. The run overrides two schemas, its own and `publish`, and a key of either is accepted. Without that check a typo would leave the YAML value in force without a word, and on the LSDF, where the default paths are writable, the release would land in the production directory.

### 9.1 On Slurm

One script serves every source, which it takes from the environment:

```bash
RELEASE=v0.1.0 SOURCES=barra2_r2 bash scripts/weather/healpix_process_lsdf.sbatch
```

Run it with `bash`: it creates `logs/`, then submits itself with its Slurm log there. Everything else has a default, overridden the same way, which is how a heavier source gets more room:

```bash
RELEASE=v0.1.0 SOURCES=icon_dream_global YEARS="2010 2011" WORKERS=17 \
    TIME_LIMIT=48:00:00 bash scripts/weather/healpix_process_lsdf.sbatch
```

| variable | default | notes |
|---|---|---|
| `RELEASE` | none | required, `v<major>.<minor>.<patch>` |
| `SOURCES` | none | required, space-separated list |
| `YEARS` | `2010` | space-separated list |
| `MONTHS` | every month | space-separated, zero-padded |
| `VARIABLES` | every variable | space-separated canonical names |
| `WORKERS` | `12` | processes in the pool |
| `BLOCK_MEMORY_MB` | `8192` | per-worker block budget |
| `PUBLISH` | `yes` | `no` passes `--no-publish` |
| `DRY_RUN` | `no` | `yes` passes `--dry-run`: tasks and weights are resolved, nothing is written |
| `EXTRA_OPTS` | empty | further `-o key=value`, space separated, no commas; passed last, so they win over the settings above |
| `TIME_LIMIT` | `24:00:00` | wall clock, for this job and its successors |
| `CONDA_ENV` | `healpix` | environment to activate |
| `LSDF`, `RAW`, `RESOURCES`, `ENERGYBENCH`, `WORK` | under `/lsdf/kit/scc/projects/renewbench` | the paths passed on with `-o` |

`DRY_RUN` and `EXTRA_OPTS` test the setup before the real run. A dry run goes through the queue like everything else, because it resolves the weights and *computes* them where there are none, which does not belong on a login node. `EXTRA_OPTS` caps a probe at a lower level without editing the script, which costs a quarter of the data per level:

```bash
RELEASE=v0.0.1 SOURCES=barra2_r2 MONTHS=01 PUBLISH=no \
    EXTRA_OPTS="healpix_max_level.barra2_r2=6" \
    bash scripts/weather/healpix_process_lsdf.sbatch
```

A probe run takes a release of its own, never the one that will be published: a tagged release is never regridded again, only described again (§10). Afterwards its `status.pickle` under `<RESOURCES>/<model_name>/<time_res>/` has to go, or the release run skips the months it probed while the published repository lacks them, and the completeness gate sees nothing wrong because `pending_keys()` is empty by then.

**The job re-submits itself.** `--signal=B:USR1@600` tells Slurm to signal the batch shell ten minutes before the time limit; the handler submits an identical job with the same release, sources, years and workers, then exits. Since the checkpoint records every finished `(year, month, variable)` key, the successor skips what its predecessor completed, and a regrid that outlasts the queue's time limit finishes without anyone resubmitting it. The successor is submitted as the predecessor gives up, never beside it, because a repository takes one writer at a time (§8). The month in flight when the signal arrives goes with the session and is regridded again, as a key is recorded only once its month is committed (§6.3).

## 10. Publishing a release

A source is published when, and only when, its whole run finished: no key of the selection is still pending and no month of it was without raw data. Until then the repository is written and the checkpoint recorded, but nothing is tagged, and the run ends by naming what is missing. The next source is processed regardless, so one source's gap does not stop the others.

What happens once a source is complete:

1. The branch is tagged with the release. The tag is what the release's readers see, and it is what makes a rerun of the same release a no-op.
2. The repository is read back at that tag, which is where the STAC records get their levels, variables, vertical coordinates, time span and bounding box from. They describe what is stored, not what the run meant to store.
3. One Item per level and one Collection over them are built, validated against the real STAC schemas, and written to `<dst_dir_proc>/stac/<collection id>/` as a static catalog.
4. On the LSDF route the records are moved into `lsdf.dst_dir_inbox`, which the VM publishes from within minutes. On the S3 route they go to the STAC API directly. With `--no-publish` step 4 is skipped and the JSON stays local.

The Collection is `<model>-<resolution>__<release>`, e.g. `barra2_r2-pt1h__v0.1.0`, and its Items are `<model>-<resolution>-level_<N>`. Each Item names its level's group in the repository, and describes it as a datacube: its dimensions (`time`, `cell`, and the vertical coordinate where there is one), its variables, and the level's cell count and extent.

Beyond the published extensions, an Item carries three fields and a Collection two:

| Field | Where | Value |
|---|---|---|
| `healpix:level` | Item | The level, which is also the group it names |
| `healpix:order` | Item | The cell ordering, always `nested` |
| `healpix:n_cells` | Item | How many cells the level holds. A regional source holds fewer than the level's `12 * 4**level`, and the `cell` dimension's extent is the ID range, not a count |
| `weather:source_grid` | Collection | The grid the source itself is on |
| `weather:native_resolution` | Collection | The source's own time step |

Everything else a reader needs is in a standard field: the variables with their units and dimensions in `cube:variables`, the pyramid's span in `summaries.healpix:level`, the remap and the coarsening rule in the processor provider's `processing:lineage`. The grid fields mirror the CF grid mapping the store itself carries, so a record and its data cannot disagree (§11).

The repository itself is written where the publishing config points, under the prefix `weather/<model_name>/<resolution>/repository`, with the resolution as an ISO 8601 duration (`PT1H`, `PT20M`). With `--no-publish` it lands in the run's work directory instead, at `<paths.dst_dir_proc>/icechunk/<model_name>/<resolution>/repository`. The YAML's `dst_dir_proc` is a local default; the batch job points it at the release's own directory. Logs go to `<dst_dir_proc>/logs/`.

`barra2_c2` and `barra2_c2_20min` share one `model_name` and one set of weights, and differ in their resolution, so they are two repositories and two Collections under one model.

The publishing config is the shared [`configs/publish/publish.yaml`](../configs/publish/publish.yaml), described in the [usage guide](guide_usage.md).

### 10.1 What a repository keeps

Nothing in the pipeline deletes anything. Every release stays readable at its tag, and a later release adds snapshots instead of replacing them. Chunks are content-addressed, so a release that rewrites a month it already holds costs the new chunks only.

Cleaning up is a separate, manual operation and has one hard requirement. `Repository.expire_snapshots(older_than)` marks snapshots unreachable, and `Repository.garbage_collect(delete_object_older_than)` then deletes the objects no reachable snapshot refers to. The cutoff must lie before the start of the longest write session that can still be running, or the collector deletes chunks a worker has written and not yet committed. A batch job may run for 24 hours (§9.1), so the cutoff belongs several days in the past, and no collection may run while a job writes. Run it with `dry_run=True` first; it reports what it would delete.

### 10.2 Order of magnitude on disk

Measured on the full-level January runs, temperature stores at 1.0 to 1.5 bytes per value, including the pyramid, with `zlib` level 1 and shuffle. The noisier fields compress worse, so 2 bytes per value is the figure to plan with. A pyramid from level 0 holds about 4/3 of the top level's cells.

One year of one source, at 2 bytes per value and its default variable set:

| Source | Fields | L8 | L9 | L10 | L11 |
|---|---|---|---|---|---|
| `barra2_r2` | 49 | 0.16 TB | **0.64 TB** | | |
| `barra2_c2` | 54 | 0.05 TB | 0.18 TB | 0.72 TB | **2.89 TB** |
| `barra2_c2_20min` | 54 | 0.14 TB | 0.54 TB | 2.16 TB | **8.66 TB** |
| `era5_global` | 33 | **0.61 TB** | | | |
| `icon_dream_global` | 97 | 1.78 TB | **7.13 TB** | | |
| `icon_dream_eu` | 97 | 0.10 TB | 0.38 TB | **1.54 TB** | |

Bold is the `max_level` configured in [`configs/weather/regrid_healpix.yaml`](../configs/weather/regrid_healpix.yaml). A field is one variable on one vertical level, so a 3-D variable counts once per level. The full matrix over the sources' own time spans (BARRA2 from 1979, ERA5 from 1940, ICON-DREAM from 2010) is several hundred terabytes, which no quota here carries. Each release's selection of years, variables and levels is therefore a sizing decision, and each level costs four times its predecessor.

## 11. Other things worth knowing

- **`min_level` is a contract**, shared by every source: whatever their native resolution, all of them land on one common coarse level, so any two sources can be compared there. `max_level` is chosen per source, near its native resolution.
- **Variables are renamed to canonical names** at load (`t2m`/`tas` → `2m_temperature`). Everything downstream (store keys, checkpoint keys, CLI arguments) uses the canonical name.
- **A raw folder is named after the regrid source, a download config after the provider's product.** `raw/weather/` holds `barra2_r2`, `barra2_c2`, `era5_global`, `icon_dream_eu` and `icon_dream_global`, one per source (`barra2_c2` and `barra2_c2_20min` share one). The model behind `era5_global` is ERA5; the suffix names its domain, so the source reads alongside `icon_dream_global` and `icon_dream_eu`. The download configs are `barra2.yaml`, `era5.yaml`, `icon_dream_eu.yaml` and `icon_dream_global.yaml`: one API and one credential per product, so `barra2.yaml` covers R2 and C2 alike.
- **Vertical coordinates are structural.** A store holds one coordinate array per dimension name, so variables with different level sets get numbered siblings (`level`, `level_1`). ICON's turbulent kinetic energy lives on 11 *interfaces* where other 3-D fields live on 10 *layers*, which is a real distinction and not an off-by-one.
- **The grid is described in the data**, as DKRZ's HEALPix stores describe theirs. Each group carries `healpix_level`, `healpix_nside` and `healpix_order`, plus `grid_doctor_coarsened_from_level` on every level below the finest, and holds a scalar `crs` variable with `grid_mapping_name: healpix` that each variable points at through `grid_mapping`. A reader needs no catalog to know what grid it has.
- **The source's own grid attributes are dropped** on the way in. cfgrib puts the GRIB message's keys on everything it decodes, `GRIB_gridType`, `GRIB_Nx`, `GRIB_Ny` and the corner coordinates among them, which would tell a reader the cells are a regular lat/lon field. `history` goes with them, since cfgrib writes the path of the file it read into it. The CF attributes stay, and the vertical coordinate keeps what the source said it is, down to the unit.
