#!/usr/bin/env python
"""HEALPIX REGRIDDING SCRIPT.

Regrid weather reanalysis sources onto a shared HEALPix pyramid, write each
(model, resolution) into one Icechunk repository and publish the release as STAC.
"""

from argparse import ArgumentParser, Namespace
from pprint import pformat
from typing import cast

from loguru import logger

from rbc.config.loader import load_config, parse_key_value_pairs, parse_release
from rbc.config.schema import PublishConfig, RegridHealpixConfig
from rbc.utils.logs import setup_logging
from rbc.weather.regridding.datasets import WEATHER_SOURCES
from rbc.weather.regridding.processor import HealpixProcessor

SOURCE = "regrid_healpix"


def parse_arguments() -> Namespace:
    """Parse command line arguments.

    Returns:
        argparse.Namespace: Namespace parsed command line arguments.
    """
    parser = ArgumentParser(prog="HEALPix regridding into Icechunk and STAC")
    parser.add_argument(
        "-r",
        "--release",
        required=True,
        type=parse_release,
        help=(
            "The release to write and publish, as v<major>.<minor>.<patch>. It tags the "
            "repositories and names the STAC Collections. Initial full runs use v0.1.0; "
            "raise it for new data, as a reused release writes nothing new."
        ),
    )
    parser.add_argument(
        "--sources",
        nargs="+",
        type=str,
        choices=list(WEATHER_SOURCES),
        default=list(WEATHER_SOURCES),
        metavar="SOURCES",
        help=f"Sources to regrid. Choices: {list(WEATHER_SOURCES)}.",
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
        help=(
            "Canonical variable names to regrid. Default: every variable present in "
            "the raw files."
        ),
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        metavar="N",
        help=(
            "Regrid a month's tasks in N parallel processes. Each needs its own memory "
            "budget, so size N against block_memory_mb rather than against core count. "
            "Default: 1."
        ),
    )
    parser.add_argument(
        "--no-publish",
        dest="publish",
        action="store_false",
        help=(
            "Write the Icechunk repository and the STAC JSON into the processed data "
            "directory only, instead of publishing them."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Resolve tasks and weights without writing to the store.",
    )
    parser.add_argument(
        "--no-resume",
        dest="resume",
        action="store_false",
        help="Regrid every task of the selection, even one the checkpoint holds.",
    )
    parser.add_argument(
        "-o",
        "--cfg_options",
        action="append",
        help=(
            "Override YAML config values (supports nested keys), one -o per value. "
            "Example: -o paths.dst_dir_raw=/your/raw/path/ "
            "-o paths.dst_dir_proc=/your/proc/path/ -o healpix_max_level.era5_global=7"
        ),
    )
    return parser.parse_args()


def main() -> None:
    """Coordinating the HEALPix regrid of every selected source."""
    args = parse_arguments()
    overrides = parse_key_value_pairs(args.cfg_options) if args.cfg_options else None

    # One "-o" set serves both schemas, so both calls check their keys against both:
    # else a key meant for the publish config would read as a typo here.
    shared = (SOURCE, "publish")
    cfg = cast(
        RegridHealpixConfig,
        load_config(source=SOURCE, overrides=overrides, shared_with=shared),
    )
    publish_cfg = cast(
        PublishConfig,
        load_config(source="publish", overrides=overrides, shared_with=shared),
    )
    setup_logging(output_dir=cfg.paths.dst_dir_proc)

    logger.info(f"Flags for processing:\n{pformat(vars(args), sort_dicts=False)}")
    logger.info(
        f"Config schema for processing:\n{pformat(cfg.model_dump(), sort_dicts=False)}"
    )

    processor = HealpixProcessor(
        cfg=cfg,
        release=args.release,
        publish_cfg=publish_cfg,
        years=args.years,
        months=args.months,
        variables=args.variables,
        sources=args.sources,
        publish=args.publish,
        workers=args.workers,
        dry_run=args.dry_run,
        resume=args.resume,
    )
    processor.process_data()


if __name__ == "__main__":
    main()
