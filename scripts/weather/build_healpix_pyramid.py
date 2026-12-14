#!/usr/bin/env python
"""HEALPIX PYRAMID REGRIDDING SCRIPT.

Regrid weather reanalysis sources onto a shared HEALPix pyramid and write each
(model_name, time_res) into one Icechunk repository, one group per level.

One commit per month: the coordinator reserves the month, hands each task a
fork of its session, merges the forks the workers return, and commits. Only
then are the month's keys recorded in the checkpoint, so a crash costs the
month and never leaves a key recorded that isn't durable.
"""

import argparse
from argparse import ArgumentParser
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import icechunk as ic
import pandas as pd
from loguru import logger

from rbc.config.loader import load_config, parse_key_value_pairs
from rbc.utils.logs import setup_logging
from rbc.weather.regridding.barra2 import Barra2Regridder
from rbc.weather.regridding.era5 import Era5Regridder
from rbc.weather.regridding.icon_dream import IconDreamRegridder
from rbc.weather.regridding.store import HealpixZarrWriter
from rbc.weather.utils import checkpoint_path, weights_cache_dir

SOURCE = "regrid_healpix"

REGRIDDER_CLASSES = {
    "era5": Era5Regridder,
    "barra2_r2": Barra2Regridder,
    "barra2_c2": Barra2Regridder,
    "barra2_c2_20min": Barra2Regridder,
    "icon_dream_global": IconDreamRegridder,
    "icon_dream_eu": IconDreamRegridder,
}

# Barra2Regridder/IconDreamRegridder each need a "model" kwarg the other
# regridders don't -- kept separate from REGRIDDER_CLASSES so the main loop's
# constructor call stays generic for every source.
_EXTRA_KWARGS: dict[str, dict] = {
    "barra2_r2": {"model": "R2"},
    "barra2_c2": {"model": "C2"},
    "barra2_c2_20min": {"model": "C2_20min"},
    "icon_dream_global": {"model": "global"},
    "icon_dream_eu": {"model": "eu"},
}

# Maps each source_name to its contract "model_name" for the regridded output
# store. barra2_c2 and barra2_c2_20min deliberately share one ("barra2_c2")
# -- they're the same physical model/grid, sampled at two temporal
# resolutions, distinguished by the "1h"/"20min" subdirectory instead.
_MODEL_NAME: dict[str, str] = {
    "era5": "era5",
    "barra2_r2": "barra2_r2",
    "barra2_c2": "barra2_c2",
    "barra2_c2_20min": "barra2_c2",
    "icon_dream_global": "icon_dream_global",
    "icon_dream_eu": "icon_dream_eu",
}

# Each source's temporal resolution, per the weather Zarr contract's
# "{model_name}/{time_res}/level_{N}.zarr" output layout.
_TIME_RES: dict[str, str] = {
    "era5": "1h",
    "barra2_r2": "1h",
    "barra2_c2": "1h",
    "barra2_c2_20min": "20min",
    "icon_dream_global": "1h",
    "icon_dream_eu": "1h",
}


def parse_arguments() -> argparse.Namespace:
    """Parse command line arguments.

    Returns:
        argparse.Namespace: Parsed command line arguments.
    """
    parser = ArgumentParser(prog="HEALPix pyramid regridding")

    parser.add_argument(
        "--sources",
        nargs="+",
        type=str,
        choices=list(REGRIDDER_CLASSES),
        default=list(REGRIDDER_CLASSES),
        help=f"Sources to regrid. Choices: {list(REGRIDDER_CLASSES)}.",
    )
    parser.add_argument(
        "-y",
        "--years",
        nargs="+",
        type=int,
        required=True,
        help="Years to regrid. Example: -y 2020 2021.",
    )
    parser.add_argument(
        "-m",
        "--months",
        nargs="+",
        type=str,
        choices=[f"{i:02d}" for i in range(1, 13)],
        default=None,
        metavar="MONTHS",
        help="Months to regrid (01-12). Example: -m 01 02 03. Default: all months.",
    )
    parser.add_argument(
        "-v",
        "--variables",
        nargs="+",
        type=str,
        default=None,
        metavar="VARIABLES",
        help="Canonical variable names to regrid. Default: every variable "
        "present in the raw files.",
    )
    parser.add_argument(
        "--healpix-min-level",
        type=int,
        default=None,
        help="Override the shared min_level from the config.",
    )
    parser.add_argument(
        "--healpix-max-level",
        action="append",
        metavar="SOURCE=LEVEL",
        help="Override one source's max_level from the config. "
        "Example: --healpix-max-level era5=7. Repeatable.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        metavar="N",
        help="Regrid a source's variables in N parallel processes. Each needs "
        "its own memory budget, so size N against block_memory_mb rather than "
        "against core count. Default: 1.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Resolve tasks/weights without writing to the store.",
    )
    parser.add_argument(
        "--no-resume",
        dest="resume",
        action="store_false",
        help="Do not resume from a previous checkpoint.",
    )
    parser.set_defaults(resume=True)

    parser.add_argument(
        "-o",
        "--cfg_options",
        action="append",
        help="Override YAML config values (supports nested keys). "
        "Example: -o healpix_min_level=5",
    )
    return parser.parse_args()


def _parse_max_level_overrides(pairs: list[str] | None) -> dict[str, int]:
    """Parse repeatable SOURCE=LEVEL overrides into a dict.

    Args:
        pairs (list[str] | None): Raw "source=level" strings from the CLI.

    Returns:
        dict[str, int]: Mapping of source name to overridden max_level.

    Raises:
        ArgumentTypeError: If a pair isn't in "source=level" format.
    """
    overrides: dict[str, int] = {}
    for pair in pairs or []:
        if "=" not in pair:
            raise argparse.ArgumentTypeError(
                f"Invalid format '{pair}', expected source=level"
            )
        source, level = pair.split("=", 1)
        overrides[source] = int(level)
    return overrides


def _build(name: str, args: argparse.Namespace, cfg: Any) -> tuple:
    """Build the writer and regridder for one source.

    Args:
        name (str): Source key, e.g. "icon_dream_global".
        args (argparse.Namespace): Parsed command-line flags.
        cfg (Any): Loaded regrid_healpix configuration.

    Returns:
        tuple: (writer, regridder, model_name, time_res).
    """
    min_level = args.healpix_min_level or cfg.healpix_min_level
    model_name = _MODEL_NAME[name]
    time_res = _TIME_RES[name]

    writer = HealpixZarrWriter(
        min_level=min_level,
        compressor=cfg.compressor,
        compression_level=cfg.compression_level,
        shuffle=cfg.shuffle,
        block_memory_mb=cfg.block_memory_mb,
    )
    regridder = REGRIDDER_CLASSES[name](
        raw_dir=cfg.paths.dst_dir_raw,
        source_name=name,
        weights_cache_dir=weights_cache_dir(cfg.paths.resources_dir, model_name),
        checkpoint_path=checkpoint_path(cfg.paths.resources_dir, model_name, time_res),
        min_level=min_level,
        max_level=_parse_max_level_overrides(args.healpix_max_level).get(
            name, cfg.healpix_max_level[name]
        ),
        variables=args.variables or [],
        years=args.years,
        months=args.months,
        dry_run=args.dry_run,
        resume=args.resume,
        block_memory_mb=cfg.block_memory_mb,
        **_EXTRA_KWARGS.get(name, {}),
    )
    return writer, regridder, model_name, time_res


def _regrid_key(
    name: str, key: tuple, session: Any, args: argparse.Namespace, cfg: Any
) -> tuple:
    """Regrid one `(year, month, variable)` key and write it through `session`.

    The unit of work handed to a worker. It touches neither the checkpoint nor
    the repository's branch: the coordinator merges the session back, commits,
    and only then records the key, so a worker dying mid-write leaves the key
    unfinished.

    Args:
        name (str): Source key, e.g. "icon_dream_global".
        key (tuple): The (year, month, variable) key to regrid.
        session (Any): The `ForkSession` to write through, or the
            coordinator's own session for a key that creates arrays.
        args (argparse.Namespace): Parsed command-line flags.
        cfg (Any): Loaded regrid_healpix configuration.

    Returns:
        tuple: (the key, the session it was written through). The key is None
            if the source held no data for it, which writes nothing.
    """
    writer, regridder, _, _ = _build(name, args, cfg)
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

    One commit covers one month, so the month is the unit the coordinator
    hands out, merges and records.

    Args:
        keys (list[tuple]): The (year, month, variable) keys to regrid.

    Returns:
        list[tuple[tuple, list[tuple]]]: ((year, month), its keys) pairs.
    """
    months: dict[tuple, list[tuple]] = defaultdict(list)
    for key in keys:
        months[key[:2]].append(key)
    return sorted(months.items())


def _split_by_novelty(keys: list[tuple], seen: set[str]) -> tuple[list, list]:
    """Split a month's keys into those that may create arrays and the rest.

    A variable's first key creates its array and, for a 3D variable, the
    vertical coordinate its level set needs. That coordinate is shared, and
    two forks creating the same array cannot be merged, so such keys run in
    the coordinator's own session instead of a fork. The checkpoint is the
    test: a variable no finished key ever named has nothing in the repository
    yet. Losing the checkpoint therefore costs speed, never correctness.

    Args:
        keys (list[tuple]): One month's (year, month, variable) keys.
        seen (set[str]): Variables the checkpoint already knows.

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


def _run_month(
    name: str,
    keys: list[tuple],
    session: ic.Session,
    seen: set[str],
    args: argparse.Namespace,
    cfg: Any,
) -> tuple[list[tuple], list[tuple]]:
    """Regrid one month's keys into `session`, merging every fork back into it.

    Args:
        name (str): Source key, e.g. "icon_dream_global".
        keys (list[tuple]): That month's keys.
        session (ic.Session): The coordinator's session for this month.
        seen (set[str]): Variables the checkpoint already knows; grows here.
        args (argparse.Namespace): Parsed command-line flags.
        cfg (Any): Loaded regrid_healpix configuration.

    Returns:
        tuple[list[tuple], list[tuple]]: (keys written, keys whose task
            raised). A key the source had no data for counts as neither.
    """
    written: list[tuple] = []
    failed: list[tuple] = []
    serial, parallel = _split_by_novelty(keys, seen)
    if serial:
        logger.info(
            f"'{name}': {len(serial)} key(s) create arrays and run in the "
            f"coordinator: {[k[-1] for k in serial]}"
        )
    for key in serial:
        try:
            done, _ = _regrid_key(name, key, session, args, cfg)
            if done:
                written.append(done)
        except Exception:
            failed.append(key)
            logger.exception(f"'{name}': task {key} failed.")

    if not parallel:
        return written, failed

    # One fork per task, all taken before any worker starts: a fork sees the
    # session's uncommitted changes, so the arrays the serial keys just
    # created are visible to them.
    forks = {key: session.fork() for key in parallel}
    merge_back = []
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(_regrid_key, name, key, fork, args, cfg): key
            for key, fork in forks.items()
        }
        # as_completed hands the next free task to the next free worker, so a
        # short 2D variable never waits behind a long 3D one.
        for future in as_completed(futures):
            try:
                # Raises what the worker raised, so a failed key is reported
                # rather than recorded as finished.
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


def _repository(cfg: Any, model_name: str, time_res: str) -> ic.Repository:
    """Open (or create) one source's repository.

    Args:
        cfg (Any): Loaded regrid_healpix configuration.
        model_name (str): Contract "model_name".
        time_res (str): "1h" or "20min".

    Returns:
        ic.Repository: The repository for this (model_name, time_res).
    """
    # Inside the run's work directory for now, where --no-publish will keep it
    # too; the publish route and the ISO resolution in the prefix follow once
    # the processor owns this.
    path = Path(cfg.paths.dst_dir_proc, "icechunk", model_name, time_res, "repository")
    path.mkdir(parents=True, exist_ok=True)
    return ic.Repository.open_or_create(ic.local_filesystem_storage(str(path)))


def main() -> None:
    """Hand out every (year, month, variable) task and record what finishes."""
    args = parse_arguments()

    overrides = parse_key_value_pairs(args.cfg_options) if args.cfg_options else None
    cfg = load_config(source=SOURCE, overrides=overrides)
    setup_logging(output_dir=cfg.paths.dst_dir_proc)
    logger.info(f"Flags for the '{SOURCE}' regrid:\n{args}")
    logger.info(f"Config for the '{SOURCE}' regrid:\n{cfg}")

    failed: list[tuple] = []
    for name in args.sources:
        writer, regridder, model_name, time_res = _build(name, args, cfg)
        keys = regridder.pending_keys()
        if not keys:
            logger.info(f"'{name}': nothing left to regrid.")
            continue

        if args.dry_run:
            logger.info(f"'{name}': {len(keys)} task(s) pending, writing nothing.")
            for key in keys:
                regridder.regrid_key(key)
            continue

        repo = _repository(cfg, model_name, time_res)
        months = _by_month(keys)
        logger.info(
            f"'{name}': {len(keys)} task(s) in {len(months)} month(s) over "
            f"{args.workers} worker(s)."
        )

        # Reserved before any worker starts: the axis can only grow forwards,
        # so a worker reaching a later month first would lock the earlier ones
        # out. The levels' cell coordinates come with it, since a fork may not
        # create them.
        session = repo.writable_session("main")
        times = pd.DatetimeIndex([]).append(
            [regridder.expected_times(task) for task in regridder.tasks()]
        )
        writer.reserve_levels(
            session,
            times.sort_values(),
            range(regridder.min_level, regridder.max_level + 1),
        )
        if session.has_uncommitted_changes:
            session.commit(f"{name}: reserve {times.size} timesteps")

        seen = {key[-1] for key in regridder.checkpoint}
        for month, month_keys in months:
            session = repo.writable_session("main")
            written, month_failed = _run_month(
                name, month_keys, session, seen, args, cfg
            )
            failed += month_failed
            if not written:
                continue
            # Committed first, recorded second: a key in the checkpoint must
            # always be one a reader can find.
            snapshot = session.commit(f"{name}: {month[0]}-{month[1]}")
            for key in written:
                regridder.mark_done(key)
            logger.info(
                f"'{name}': {month[0]}-{month[1]} committed as {snapshot}, "
                f"{len(written)} key(s) recorded."
            )

    if failed:
        raise RuntimeError(
            f"{len(failed)} task(s) failed and stayed unfinished in the "
            f"checkpoint: {failed}. Everything else was written and recorded; "
            "rerun to pick these up."
        )


if __name__ == "__main__":
    main()
