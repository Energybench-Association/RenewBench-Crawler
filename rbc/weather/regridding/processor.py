"""HEALPIX PROCESSOR.

Regrid weather sources onto a shared HEALPix pyramid, write each (model, resolution)
into one versioned Icechunk repository, and describe the release as STAC records
(s. `HealpixProcessor`).

One commit per month: the coordinator reserves the month, hands each task a fork of its
session, merges the forks the workers return, and commits. Only then are the month's
keys recorded in the checkpoint, so a crash costs the month and never leaves a key
recorded that isn't durable. A source is tagged and published only once every task of
the run has finished, so a release never describes a half-written pyramid.
"""

from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

import icechunk as ic
import pandas as pd
from loguru import logger

from rbc.config.schema import PublishConfig, RegridHealpixConfig
from rbc.publish.icechunk_store import (
    StorageInfo,
    get_storage_location,
    open_or_create_repository,
)
from rbc.publish.stac import (
    WeatherStacBuilder,
    drop_stac,
    publish_stac,
    validate,
    write_stac,
)
from rbc.utils.temporal import get_resolution
from rbc.weather.regridding.barra2 import Barra2Regridder
from rbc.weather.regridding.base import GridRegridder
from rbc.weather.regridding.datasets import WEATHER_SOURCES, WeatherSource
from rbc.weather.regridding.era5 import Era5Regridder
from rbc.weather.regridding.icon_dream import IconDreamRegridder
from rbc.weather.regridding.store import (
    HealpixZarrWriter,
    repository_config,
    summarize_store,
)
from rbc.weather.utils import checkpoint_path, weights_cache_dir

# Which regridder serves a source, and the "model" kwarg the shared classes need
_REGRIDDERS: dict[str, tuple[type[GridRegridder], dict]] = {
    "era5_global": (Era5Regridder, {}),
    "barra2_r2": (Barra2Regridder, {"model": "R2"}),
    "barra2_c2": (Barra2Regridder, {"model": "C2"}),
    "barra2_c2_20min": (Barra2Regridder, {"model": "C2_20min"}),
    "icon_dream_global": (IconDreamRegridder, {"model": "global"}),
    "icon_dream_eu": (IconDreamRegridder, {"model": "eu"}),
}


@dataclass(frozen=True)
class _RunSpec:
    """What a worker needs to rebuild a source's regridder and writer.

    Small and picklable on purpose: a task crosses the process boundary as this plus
    its key, never as a built regridder carrying a checkpoint and open files.

    Attributes:
        cfg (RegridHealpixConfig): The run's configuration, levels and paths included.
        years (tuple[int, ...]): Years to regrid.
        months (tuple[str, ...] | None): Zero-padded months, None for all of them.
        variables (tuple[str, ...]): Canonical variable names, empty for all of them.
        dry_run (bool): Resolve tasks and weights without writing.
        resume (bool): Skip what the checkpoint already holds.
    """

    cfg: RegridHealpixConfig
    years: tuple[int, ...]
    months: tuple[str, ...] | None
    variables: tuple[str, ...]
    dry_run: bool
    resume: bool


def _build(spec: _RunSpec, name: str) -> tuple[HealpixZarrWriter, GridRegridder]:
    """Build the writer and regridder for one source.

    Args:
        spec (_RunSpec): The run's configuration and selection.
        name (str): Source key, e.g. "icon_dream_global".

    Returns:
        tuple[HealpixZarrWriter, GridRegridder]: The writer and the regridder.
    """
    cfg = spec.cfg
    source = WEATHER_SOURCES[name]
    regridder_cls, extra = _REGRIDDERS[name]

    writer = HealpixZarrWriter(
        min_level=cfg.healpix_min_level,
        compressor=cfg.compressor,
        compression_level=cfg.compression_level,
        shuffle=cfg.shuffle,
        block_memory_mb=cfg.block_memory_mb,
    )
    regridder = regridder_cls(
        raw_dir=cfg.paths.dst_dir_raw,
        source_name=name,
        weights_cache_dir=weights_cache_dir(cfg.paths.resources_dir, source.model_name),
        checkpoint_path=checkpoint_path(
            cfg.paths.resources_dir, source.model_name, source.time_res
        ),
        min_level=cfg.healpix_min_level,
        max_level=cfg.healpix_max_level[name],
        variables=list(spec.variables),
        years=list(spec.years),
        months=list(spec.months) if spec.months else None,
        dry_run=spec.dry_run,
        resume=spec.resume,
        block_memory_mb=cfg.block_memory_mb,
        **extra,
    )
    return writer, regridder


def _regrid_key(spec: _RunSpec, name: str, key: tuple, session: object) -> tuple:
    """Regrid one `(year, month, variable)` key and write it through `session`.

    The unit of work handed to a worker. It touches neither the checkpoint nor the
    repository's branch: the coordinator merges the session back, commits, and only
    then records the key, so a worker dying mid-write leaves the key unfinished.

    Args:
        spec (_RunSpec): The run's configuration and selection.
        name (str): Source key, e.g. "icon_dream_global".
        key (tuple): The (year, month, variable) key to regrid.
        session (object): The `ForkSession` to write through, or the coordinator's own
            session for a key that creates arrays.

    Returns:
        tuple: (the key, the session it was written through). The key is None if the
            source held no data for it, which writes nothing.
    """
    writer, regridder = _build(spec, name)
    pyramid = regridder.regrid_key(key)
    if not pyramid:
        return None, session
    writer.append(
        session,
        task=key,
        pyramid=pyramid,
        encoding=regridder.encoding_for(key[-1]),
        quantization_step=regridder.quantization_step(key[-1]),
    )
    return key, session


def _by_month(keys: list[tuple]) -> list[tuple[tuple, list[tuple]]]:
    """Group keys by the month they write, in chronological order.

    One commit covers one month, so the month is the unit the coordinator hands out,
    merges and records.

    Args:
        keys (list[tuple]): The (year, month, variable) keys to regrid.

    Returns:
        list[tuple[tuple, list[tuple]]]: ((year, month), its keys) pairs.
    """
    months: dict[tuple, list[tuple]] = defaultdict(list)
    for key in keys:
        months[key[:2]].append(key)
    return sorted(months.items())


def _barren_months(regridder: GridRegridder) -> list[str]:
    """Why the selected months without raw data keep a source from being released.

    `empty_tasks()` reads the raw files only, so this is answerable before anything is
    regridded as well as after (s. `_completeness`).

    Args:
        regridder (GridRegridder): The source's regridder.

    Returns:
        list[str]: One reason, or nothing if every selected month has raw data.
    """
    if barren := regridder.empty_tasks():
        return [f"no raw data at all for {barren}"]
    return []


class HealpixProcessor:
    """Regrids weather sources onto HEALPix and publishes each one as a release.

    One repository per (model_name, time_res), one group per pyramid level, one STAC
    Collection per release with one Item per level. Unlike `EnergyProcessor` there is
    no subclass per source: what differs between sources is the `GridRegridder` that
    serves it (s. `_REGRIDDERS`) and the texts in `WEATHER_SOURCES`.

    Attributes:
        cfg (RegridHealpixConfig): The run's configuration.
        release (str): The release to write and publish, e.g. "v0.1.0".
        publish_cfg (PublishConfig): Where releases are published.
        publish (bool): Whether to publish, or only write locally.
        workers (int): Processes a month's tasks are spread over.
        sources (list[str]): The sources of this run, in order.
        spec (_RunSpec): What a worker needs to rebuild a source (s. `_RunSpec`).
    """

    def __init__(
        self,
        cfg: RegridHealpixConfig,
        release: str,
        publish_cfg: PublishConfig,
        years: list[int],
        months: list[str] | None = None,
        variables: list[str] | None = None,
        sources: list[str] | None = None,
        publish: bool = True,
        workers: int = 1,
        dry_run: bool = False,
        resume: bool = True,
    ) -> None:
        """Initialize the processor.

        Args:
            cfg (RegridHealpixConfig): The run's configuration, with the levels and
                the paths. A CLI override belongs in it before it gets here.
            release (str): The release to write and publish, e.g. "v0.1.0".
            publish_cfg (PublishConfig): Where to publish.
            years (list[int]): Years to regrid.
            months (list[str] | None, optional): Zero-padded months (01-12). Defaults
                to None, i.e. every month.
            variables (list[str] | None, optional): Canonical variable names. Defaults
                to None, i.e. every variable the raw files hold.
            sources (list[str] | None, optional): Sources to regrid. Defaults to None,
                i.e. all of `WEATHER_SOURCES`.
            publish (bool, optional): Whether to publish the repository and the STAC
                records (s. `publish_cfg`). If False, the repository goes into the
                run's work directory and the STAC records are only written as JSON.
                Defaults to True.
            workers (int, optional): Regrid a month's tasks in this many processes.
                Each needs its own memory budget, so size it against
                `block_memory_mb` rather than against the core count. Defaults to 1.
            dry_run (bool, optional): Resolve tasks and weights, write nothing.
                Defaults to False.
            resume (bool, optional): Skip what the checkpoint already holds. Defaults
                to True.

        Raises:
            ValueError: If a source is unknown or has no `healpix_max_level`.
            ValueError: If publishing while a URL is still the config's placeholder
                (s. `PublishConfig.check_publishable`).
        """
        self.sources = list(sources) if sources else list(WEATHER_SOURCES)
        if unknown := [n for n in self.sources if n not in WEATHER_SOURCES]:
            raise ValueError(
                f"Unknown source(s) {unknown}; known are {list(WEATHER_SOURCES)}."
            )
        if missing := [n for n in self.sources if n not in cfg.healpix_max_level]:
            raise ValueError(f"The config has no 'healpix_max_level' for {missing}.")

        self.cfg = cfg
        self.release = release
        self.publish_cfg = publish_cfg
        self.publish = publish
        self.workers = workers
        self.spec = _RunSpec(
            cfg=cfg,
            years=tuple(years),
            months=tuple(months) if months else None,
            variables=tuple(variables or ()),
            dry_run=dry_run,
            resume=resume,
        )
        if publish:
            publish_cfg.check_publishable()

    # ------------------------------------------------------------------
    # ENTRYPOINT
    # ------------------------------------------------------------------
    def process_data(self) -> None:
        """Regrid and publish every source of the run, one repository at a time.

        A source that still has work left is written and recorded but not tagged or
        published, and the next source is processed regardless. What stopped it is
        raised at the end, so a rerun picks it up.

        Raises:
            RuntimeError: If any source was left unreleased.
        """
        blocked: dict[str, list[str]] = {}
        for name in self.sources:
            logger.info(f"Processing source '{name}'")
            try:
                if reasons := self._process_run(name):
                    blocked[name] = reasons
            except Exception as e:
                logger.exception(f"Processing '{name}' failed: {e}")
                raise

        if blocked:
            raise RuntimeError(
                f"{len(blocked)} source(s) were not released: "
                + "; ".join(f"'{n}': {', '.join(r)}" for n, r in blocked.items())
                + (
                    ". This was a dry run, so nothing was written: the same selection "
                    "would not release either."
                    if self.spec.dry_run
                    else ". Everything that finished was written and recorded; rerun "
                    "to pick the rest up."
                )
            )

    def _process_run(self, name: str) -> list[str]:
        """Process one source end to end: regrid, tag, describe, publish.

        1. Open the repository. If this release is already tagged, regrid nothing and
           describe that tag again: writing the records is the step most likely to
           fail on its own (a schema fetch, the inbox), and a rerun repairs it.
        2. Reserve the run's time axis, then regrid month by month, one commit each.
        3. Check that nothing is left over (s. `_completeness`).
        4. Tag the branch as the release.
        5. Read the repository back, build its Items and Collection, validate, write,
           and hand them over or publish them.

        Args:
            name (str): Source key, e.g. "icon_dream_global".

        Returns:
            list[str]: Why the source wasn't released, empty if it was.
        """
        source = WEATHER_SOURCES[name]
        _, tres_iso = get_resolution(source.time_res)
        writer, regridder = _build(self.spec, name)

        # Before the repository is even opened: the raw files already say which
        # selected months hold nothing, and that is what keeps the release back at
        # the end of the run, hours later and after everything else was written.
        barren = _barren_months(regridder)
        if barren:
            logger.warning(
                f"'{name}': {barren[0]}. A release needs every selected month, so this "
                "run writes what it can but releases nothing. Drop those months from "
                "the selection or fetch their raw data."
            )

        if self.spec.dry_run:
            keys = regridder.pending_keys()
            logger.info(f"'{name}': {len(keys)} task(s) pending, writing nothing.")
            for key in keys:
                regridder.regrid_key(key)
            return barren

        storage = get_storage_location(
            f"weather/{source.model_name}/{tres_iso}/repository",
            self.publish_cfg,
            publish=self.publish,
            local_dir=Path(self.cfg.paths.dst_dir_proc, "icechunk"),
        )
        repo = open_or_create_repository(
            storage, self.publish_cfg, config=repository_config()
        )
        # Persisted, so a later run that forgets to pass it still splits manifests
        repo.save_config()
        if self.release in repo.list_tags():
            logger.info(
                f"'{name}': release '{self.release}' is already tagged; describing it "
                "again, regridding nothing."
            )
            tagged = repo.lookup_tag(self.release)
            self._write_records(repo, source, tres_iso, storage, tagged)
            return []

        blockers = self._regrid(name, repo, writer, regridder)
        blockers += self._completeness(regridder)
        if blockers:
            logger.error(f"'{name}': not released. {'; '.join(blockers)}")
            return blockers

        snapshot = repo.lookup_branch("main")
        repo.create_tag(self.release, snapshot)
        logger.info(f"'{name}': tagged {snapshot} as release '{self.release}'.")
        self._write_records(repo, source, tres_iso, storage, snapshot)
        return []

    # ------------------------------------------------------------------
    # REGRIDDING
    # ------------------------------------------------------------------
    def _regrid(
        self,
        name: str,
        repo: ic.Repository,
        writer: HealpixZarrWriter,
        regridder: GridRegridder,
    ) -> list[str]:
        """Regrid everything still pending for one source, one commit per month.

        Args:
            name (str): Source key, e.g. "icon_dream_global".
            repo (ic.Repository): The source's repository.
            writer (HealpixZarrWriter): The writer for its pyramid.
            regridder (GridRegridder): The regridder for its raw data.

        Returns:
            list[str]: One entry per task that raised, empty if all of them finished.
        """
        keys = regridder.pending_keys()
        if not keys:
            logger.info(f"'{name}': nothing left to regrid.")
            return []

        months = _by_month(keys)
        logger.info(
            f"'{name}': {len(keys)} task(s) in {len(months)} month(s) over "
            f"{self.workers} worker(s)."
        )
        self._reserve(name, repo, writer, regridder)

        failed: list[tuple] = []
        seen = {key[-1] for key in regridder.checkpoint}
        for month, month_keys in months:
            session = repo.writable_session("main")
            written, month_failed = self._run_month(name, month_keys, session, seen)
            failed += month_failed
            if not written:
                continue
            # Committed first, recorded second: a key in the checkpoint must always be
            # one a reader can find.
            snapshot = session.commit(f"{name}: {month[0]}-{month[1]}")
            for key in written:
                regridder.mark_done(key)
            logger.info(
                f"'{name}': {month[0]}-{month[1]} committed as {snapshot}, "
                f"{len(written)} key(s) recorded."
            )
        return [f"task {key} failed" for key in failed]

    def _reserve(
        self,
        name: str,
        repo: ic.Repository,
        writer: HealpixZarrWriter,
        regridder: GridRegridder,
    ) -> None:
        """Reserve every level's time axis and cell coordinates for the whole run.

        Before any worker starts: the axis can only grow forwards, so a worker reaching
        a later month first would lock the earlier ones out. The cell coordinates come
        with it, since a fork may not create them.

        Args:
            name (str): Source key, e.g. "icon_dream_global".
            repo (ic.Repository): The source's repository.
            writer (HealpixZarrWriter): The writer for its pyramid.
            regridder (GridRegridder): The regridder, for the times and cells it will
                write.
        """
        session = repo.writable_session("main")
        times = pd.DatetimeIndex([]).append(
            [regridder.expected_times(task) for task in regridder.tasks()]
        )
        levels = range(regridder.min_level, regridder.max_level + 1)
        writer.reserve_levels(
            session,
            times.sort_values(),
            levels,
            cells=regridder.covered_cells(levels),
        )
        if session.has_uncommitted_changes:
            session.commit(f"{name}: reserve {times.size} timesteps")

    def _run_month(
        self, name: str, keys: list[tuple], session: ic.Session, seen: set[str]
    ) -> tuple[list[tuple], list[tuple]]:
        """Regrid one month's keys into `session`, merging every fork back into it.

        Args:
            name (str): Source key, e.g. "icon_dream_global".
            keys (list[tuple]): That month's keys.
            session (ic.Session): The coordinator's session for this month.
            seen (set[str]): Variables the checkpoint already knows; grows here.

        Returns:
            tuple[list[tuple], list[tuple]]: (keys written, keys whose task raised). A
                key the source had no data for counts as neither.
        """
        written: list[tuple] = []
        failed: list[tuple] = []
        # A single worker needs no fork at all: everything goes through the
        # coordinator's own session, which is also the easier path to debug.
        serial, parallel = (
            (keys, []) if self.workers == 1 else self._split_by_novelty(keys, seen)
        )
        if serial:
            logger.info(
                f"'{name}': {len(serial)} key(s) run in the coordinator: "
                f"{[k[-1] for k in serial]}"
            )
        for key in serial:
            try:
                done, _ = _regrid_key(self.spec, name, key, session)
                if done:
                    written.append(done)
            except Exception:
                failed.append(key)
                logger.exception(f"'{name}': task {key} failed.")

        if not parallel:
            return written, failed

        # One fork per task, all taken before any worker starts: a fork sees the
        # session's uncommitted changes, so the arrays the serial keys just created
        # are visible to them.
        forks = {key: session.fork() for key in parallel}
        merge_back = []
        with ProcessPoolExecutor(max_workers=self.workers) as pool:
            futures = {
                pool.submit(_regrid_key, self.spec, name, key, fork): key
                for key, fork in forks.items()
            }
            # as_completed hands the next free task to the next free worker, so a short
            # 2D variable never waits behind a long 3D one.
            for future in as_completed(futures):
                try:
                    # Raises what the worker raised, so a failed key is reported rather
                    # than recorded as finished.
                    done, fork = future.result()
                    merge_back.append(fork)
                    if done:
                        written.append(done)
                except Exception:
                    # Caught, because letting it out of the `with` would leave the
                    # pool's shutdown waiting for every task still queued.
                    failed.append(futures[future])
                    logger.exception(f"'{name}': task {futures[future]} failed.")

        if merge_back:
            session.merge(*merge_back)
        return written, failed

    @staticmethod
    def _split_by_novelty(keys: list[tuple], seen: set[str]) -> tuple[list, list]:
        """Split a month's keys into those that may create arrays and the rest.

        A variable's first key creates its array and, for a 3D variable, the vertical
        coordinate its level set needs. That coordinate is shared, and two forks
        creating the same array cannot be merged, so such keys run in the coordinator's
        own session instead of a fork. The checkpoint is the test: a variable no
        finished key ever named has nothing in the repository yet. Losing the
        checkpoint therefore costs speed, never correctness.

        Args:
            keys (list[tuple]): One month's (year, month, variable) keys.
            seen (set[str]): Variables the checkpoint already knows; grows here.

        Returns:
            tuple[list, list]: (keys to run in the coordinator, keys to fork).
        """
        serial, parallel = [], []
        for key in keys:
            if key[-1] in seen:
                parallel.append(key)
            else:
                serial.append(key)
                seen.add(key[-1])  # its first key creates it; later ones may fork
        return serial, parallel

    # ------------------------------------------------------------------
    # RELEASING
    # ------------------------------------------------------------------
    @staticmethod
    def _completeness(regridder: GridRegridder) -> list[str]:
        """Check that the run left nothing of the source unwritten.

        A regrid is resumable, so a partly written repository is normal and must not be
        released. Two things are asked for: that no key is still pending, and that
        every month of the run yielded a key at all -- a month whose raw files are
        missing yields none, and would otherwise pass unnoticed.

        Args:
            regridder (GridRegridder): The source's regridder, after the run.

        Returns:
            list[str]: What is still missing, empty if nothing is.
        """
        reasons = []
        if pending := regridder.pending_keys():
            reasons.append(f"{len(pending)} key(s) still pending, e.g. {pending[:5]}")
        return reasons + _barren_months(regridder)

    def _write_records(
        self,
        repo: ic.Repository,
        source: WeatherSource,
        tres_iso: str,
        storage: StorageInfo,
        snapshot: str,
    ) -> None:
        """Describe the tagged release as STAC records and hand them over.

        Read back from the repository at its tag, so the records describe what is
        really stored rather than what the run meant to store.

        Args:
            repo (ic.Repository): The source's repository, the release tagged.
            source (WeatherSource): The source, for the texts of its Collection.
            tres_iso (str): Its resolution as an ISO 8601 duration, e.g. "PT1H".
            storage (StorageInfo): Where the repository lives.
            snapshot (str): The release tag's snapshot ID.
        """
        summary = summarize_store(repo.readonly_session(tag=self.release))
        builder = WeatherStacBuilder(
            dataset=source.dataset,
            release=self.release,
            storage=storage,
            snapshot=snapshot,
            tres_iso=tres_iso,
        )
        items = builder.build_items(summary)
        collection = builder.build_collection(items, summary)
        validate(collection, items)
        write_stac(Path(self.cfg.paths.dst_dir_proc, "stac"), collection, items)
        if self.publish and self.publish_cfg.route == "lsdf":
            drop_stac(self.publish_cfg.lsdf.dst_dir_inbox, collection, items)
        elif self.publish:
            publish_stac(self.publish_cfg.s3.url_stac_api, collection, items)
