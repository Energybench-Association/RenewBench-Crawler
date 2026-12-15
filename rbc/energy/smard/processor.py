"""SMARD DATA PROCESSOR."""

import re
from pathlib import Path

import pandas as pd
from loguru import logger
from pandas.api.typing import SeriesGroupBy

from rbc.config.schema import PublishConfig
from rbc.coordinates.load import Run
from rbc.coordinates.mappings import (
    OFFICIAL_LOCATOR,
    OPERATOR_METADATA,
    SYSOP_CODE_COL,
    SYSOP_FUEL_COL,
    SYSOP_NAME_COL,
    SYSOP_REGION_COL,
)
from rbc.energy.smard.mappings import (
    FUELS_PER_EGE_TO_STAC,
    FUELS_TO_STAC,
    STATUS_PATTERNS_TO_STAC,
)
from rbc.energy.utils.processing import ZARR_COLS, EnergyProcessor
from rbc.energy.utils.stac.fuel import FuelTypeDefiner
from rbc.energy.utils.temporal import get_period_bounds
from rbc.publish.stac import DatasetInfo
from rbc.utils.errors import DataStructureError
from rbc.utils.io import load_df_from_file

SOURCE = "smard"

# SMARD columns
META = OPERATOR_METADATA[SOURCE]
NAME_COL = META["name_col"]  # '<plant> <block>', e.g. 'Kraftwerk Huckingen Huckingen A'
CODE_COL = META["code_col"]  # the series' ID, shared by the blocks of one series
FUEL_COL = META["fuel_col"]
REGION_COL = META["region_col"]  # the federal state (or Austrian/Luxembourg region)
BLOCK_COL = "block_id"  # a block's ID: MaStR's unit number ('SEE...') or BNetzA's
EIC_COL = "block_code"  # a block's EIC code (ENTSO-E's ID of the generation unit)
EIC_PATTERN = r"\d{2}W[0-9A-Z-]{13}"
MASTR_PATTERN = r"SEE\d{12}"  # Marktstammdatenregister's unit numbers

# Months back from the latest processed month that a reserve unit must have generated in
# to count as "active" (reserve units run on the TSOs' request, mostly in winter)
RESERVE_ACTIVE_MONTHS = 12

# Map: SMARD's raw columns → the shared layout's (s. docs/data_sources.md, renamed on loading)
SMARD_COLUMNS = {
    "fuel": "fuel_type",
    "company": "operator",
    "capacity": "generation_capacity",
}

# STAC Collection details for SMARD, its license and our processing
SMARD_DATA_URL = "https://www.smard.de/en/downloadcenter/download-power-plant-data/"
SMARD_DATASET = DatasetInfo(
    sysop=SOURCE,
    sysop_long="Bundesnetzagentur | SMARD.de",
    title="SMARD (Germany) {tres_verbose} generation per unit",
    description=(
        "{Tres_verbose} net generation in MW (the hour's average) of each generating unit "
        "of at least 100 MW in the German electricity market (incl. units in Austria "
        "and Luxembourg in German control areas), as published by the Bundesnetzagentur "
        "on SMARD.de, which receives the data from ENTSO-E.\n\n"
        'Licensed under CC BY 4.0, crediting "Bundesnetzagentur | SMARD.de" '
        f"({SMARD_DATA_URL}). Not endorsed by the Bundesnetzagentur.\n\n"
    ),
    license="CC-BY-4.0",
    license_url="https://creativecommons.org/licenses/by/4.0/",
    license_notice_url="https://www.smard.de/en/datennutzung",
    providers=[
        {
            "name": "Bundesnetzagentur | SMARD.de",
            "roles": ["producer", "licensor"],
            "url": "https://www.smard.de",
        },
        {
            "name": "EnergyBench Association",
            "roles": ["processor", "host"],
            "url": "https://www.energybench.org",
        },
    ],
    citation=(
        "Bundesnetzagentur | SMARD.de, Germany: generation per power plant unit "
        f"(Kraftwerksdaten), {SMARD_DATA_URL}. Processed and published by the "
        "EnergyBench Association, https://www.energybench.org."
    ),
    lineage=(
        "Processing into Icechunk repositories:\n"
        "- Values: SMARD's hourly values (MWh per hour, i.e. the hour's average in MW) "
        "are kept as reported, missing ones stay missing. Blocks SMARD reports in one "
        "series (e.g. a gas and a steam turbine) are one unit.\n"
        "- Times: SMARD's UTC hour starts, unchanged.\n\n"
        "Processing into STAC metadata:\n"
        "- Mappings: energy carriers, statuses and IDs are mapped to the STAC energy "
        "extension's fields; a reserve unit's status follows whether it generated in the "
        "last 12 months.\n"
        "- Locations: SMARD's own plant coordinates."
    ),
    values="{Tres_verbose} net generation (MW)",
    countries={"DE": "Germany", "AT": "Austria", "LU": "Luxembourg"},
    continents=["Europe"],
    keywords=["Germany", "SMARD", "Bundesnetzagentur"],
)


class SmardProcessor(EnergyProcessor):
    """SMARD data processor (s. `EnergyProcessor`).

    SMARD's raw data carries each unit's plant coordinates (s. `_get_own_coordinates`),
    so no coordinate finding runs.

    Attributes:
        fuel_def (FuelTypeDefiner): Definer for fuel-related energy STAC values.
        _run_files (tuple[Path, ...]): The raw files of the run being processed.
        _last_generating (dict[str, str]): Each EGE's latest month with a value > 0.
        _last_period (str | None): The latest month processed.
    """

    DATASET = SMARD_DATASET
    TZ = "Europe/Berlin"  # the raw files hold German months (s. SmardDownloader)
    COLUMNS = SMARD_COLUMNS
    EGE_COLUMNS = [
        CODE_COL,
        BLOCK_COL,
        EIC_COL,
        "plant_name",
        "operator",
        "fuel_type",
        "generation_capacity",
        "status",
    ]
    STAC_DEFAULTS = {  # s. docs/data_sources.md
        "entity_type": "unit",  # a generating unit (block) of a power plant
        "measurement_type": "net_output",  # ENTSO-E's per-unit data (SMARD's source)
    }

    def __init__(
        self,
        input_dir: Path,
        resources_dir: Path,
        output_dir: Path,
        release: str,
        publish_cfg: PublishConfig,
        publish: bool = True,
        periods: list[str] | None = None,
    ) -> None:
        """Initialize the SMARD raw data processor.

        Args:
            input_dir (Path): The directory containing subfolders of SMARD raw data.
            resources_dir (Path): The directory containing resources for coordinate finding
                (unused: SMARD gives its own coordinates).
            output_dir (Path): The output directory for processed energy generation data.
            release (str): The release to write and publish, e.g. "v0.1.0".
            publish_cfg (PublishConfig): Where to publish.
            publish (bool, optional): Whether to publish the repository and the STAC
                records (s. `publish_cfg`). If False, the repository is written into
                `output_dir` and the STAC records only as JSON. Defaults to True.
            periods (list[str] | None, optional): Years or months of raw data to
                process, e.g. ["2018", "2020-03"]. Defaults to None, i.e. all raw files.
        """
        super().__init__(
            input_dir=input_dir,
            resources_dir=resources_dir,
            output_dir=output_dir,
            release=release,
            publish_cfg=publish_cfg,
            publish=publish,
            periods=periods,
        )
        # STAC fields for SMARD (s. smard/mappings.py)
        self.fuel_def = FuelTypeDefiner(FUELS_TO_STAC, FUELS_PER_EGE_TO_STAC)

        self._run_files: tuple[Path, ...] = ()
        self._last_generating: dict[str, str] = {}
        self._last_period: str | None = None

    def _process_run(self, run: Run) -> None:
        """Process one run (s. `EnergyProcessor`), keeping its files for the coordinates.

        Args:
            run (Run): The run's EGE rows and raw files.
        """
        self._run_files = run.files
        self._last_generating = {}
        self._last_period = None
        super()._process_run(run)

    # ------------------------------------------------------------------
    # HOOKS (s. EnergyProcessor)
    # ------------------------------------------------------------------
    def _get_own_coordinates(self, df_ege_sysop: pd.DataFrame) -> pd.DataFrame:
        """Give each unit (series) its name, fuel, region and SMARD's plant coordinates.

        The coordinates aren't among a run's EGE rows, so they are read from the run's
        raw files (each block's latest). A series' blocks are one EGE, named after the
        plant and its blocks, e.g. 'Kraftwerk Lichterfelde DT / GT'.

        Args:
            df_ege_sysop (pd.DataFrame): The distinct EGE rows of a run (s. `Run.df`).

        Returns:
            pd.DataFrame: One row per EGE, with the 'sysop.*' columns, "lat", "lon" and
                "match_method".

        Raises:
            DataStructureError: If a series' blocks lie at different coordinates.
        """
        cols = [CODE_COL, BLOCK_COL, "plant_name", "block_name", FUEL_COL, REGION_COL]
        blocks = pd.concat(
            [
                load_df_from_file(f, usecols=[*cols, "lat", "lon"]).drop_duplicates()
                for f in self._run_files
            ],
            ignore_index=True,
        ).drop_duplicates(subset=[CODE_COL, BLOCK_COL], keep="last")

        units = blocks.groupby(CODE_COL, sort=True)
        if (spread := units[["lat", "lon"]].nunique() > 1).any(axis=None):
            raise DataStructureError(
                f"Blocks of one series at different coordinates: "
                f"{sorted(spread.index[spread.any(axis=1)])}"
            )

        df = pd.DataFrame(
            {
                SYSOP_NAME_COL: units["plant_name"].first()
                + " "
                + units["block_name"].agg(lambda b: " / ".join(sorted(set(b)))),
                SYSOP_FUEL_COL: units[FUEL_COL].agg(
                    lambda f: " / ".join(sorted(set(f)))
                ),
                SYSOP_REGION_COL: units[REGION_COL].first(),
                "lat": units["lat"].first(),
                "lon": units["lon"].first(),
            }
        )
        df.index.name = SYSOP_CODE_COL
        df["match_method"] = (
            df["lat"].notna().map({True: f"{OFFICIAL_LOCATOR}_id_exact"})
        )
        logger.info(
            f"SMARD's own coordinates for {int(df['lat'].notna().sum())} of {len(df)} "
            f"units ({len(blocks)} blocks)."
        )
        return df.reset_index()

    def _clean_file(
        self, df_eg: pd.DataFrame, period: str
    ) -> tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
        """Keep one row per series and hour, and check that SMARD's statuses are known.

        SMARD lists each block of a series with the series' values (e.g. Lichterfelde's
        gas and steam turbine), so the copies are dropped once they are found equal. An
        unknown status stops processing, to be classified first (s. STATUS_PATTERNS_TO_STAC).

        Args:
            df_eg (pd.DataFrame): A raw CSV's rows, in layout names, with their "id".
            period (str): The local month the CSV holds, e.g. '2025-07'.

        Returns:
            tuple[pd.DataFrame, dict[str, pd.DataFrame]]: The rows, one per series and
                hour (all blocks' details stay in the EGE info), and no rows kept out.

        Raises:
            DataStructureError: If a series' blocks report different values for an hour,
                or a status has no STAC status.
        """
        _classify_statuses(df_eg["status"])  # raises for unknown statuses

        values = df_eg.groupby(["id", "timestamp"])["value"]
        if (differ := values.nunique(dropna=False) > 1).any():
            raise DataStructureError(
                f"Blocks of one series report different values in {period}: "
                f"{sorted(set(differ.index[differ].get_level_values('id')))}"
            )
        return df_eg, {}

    def _prepare_for_zarr(
        self, df_eg: pd.DataFrame, month: str
    ) -> tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
        """Bring one raw CSV (one local month) into the shared layout for the repository.

        Return a df with columns ZARR_COLS ("id", "timestamp", and "value"):
        - "id": get from global helper (by the series' production ID)
        - "timestamp": SMARD's UTC hour start, as is
        - "value": SMARD's value (MWh per hour = the hour's average in MW), as is

        Also notes each EGE's latest month with generation (for reserve units' status).

        Args:
            df_eg (pd.DataFrame): A raw CSV's rows, with their EGE's global 'id'.
            month (str): The local month the CSV holds, e.g. '2018-02'.

        Returns:
            tuple[pd.DataFrame, dict[str, pd.DataFrame]]: The generation data in the
                ZARR_COLS layout (UTC tz-aware), one row per EGE and hour, and no rows
                kept out.

        Raises:
            DataStructureError: If an hour lies outside the month.
        """
        utc = pd.to_datetime(df_eg["timestamp"], utc=True)
        start, end = get_period_bounds(month, self.TZ)
        if not utc.between(start, end, inclusive="left").all():
            raise DataStructureError("Hours outside the local month.")

        df_zarr = (
            df_eg.assign(timestamp=utc)
            .drop_duplicates(subset=["id", "timestamp"])  # a series' blocks (s. clean)
            .reindex(columns=ZARR_COLS)
        )

        for ege_id in df_zarr.loc[df_zarr["value"] > 0, "id"].unique():
            self._last_generating[ege_id] = month
        self._last_period = max(self._last_period or month, month)
        return df_zarr, {}

    def _get_stac_fields(
        self,
        df_ege_locators: pd.DataFrame,
        df_ege_sysop: pd.DataFrame,
        active_periods: pd.Series,
        totals: pd.Series,
    ) -> pd.DataFrame:
        """Give each EGE's SMARD-specific STAC fields (the rest: s. `EnergyProcessor`).

        - "operator": "company", the latest
        - "facility_name": "plant_name", the power plant the unit belongs to
        - "fuel_type", "fuel_subtype", "hybrid_fuel_types": "fuel" (energy carrier)
          mapped to STAC's vocabulary (s. FUELS_TO_STAC)
        - "generation_capacity": the sum of its blocks' "capacity" (MW)
        - "storage_power": the same, instead, for pumped storage
        - "status": its blocks' "status" mapped to STAC's vocabulary; for reserve and
          temporarily closed units by whether they generated recently (s. `_get_statuses`)
        - "eic", "mastr": its blocks' EIC code and MaStR unit number, where it has one
          (for `_get_own_ids`)
        - "entity_type", "measurement_type": defaults (s. STAC_DEFAULTS)

        Args:
            df_ege_locators (pd.DataFrame): The EGEs, once per "id".
            df_ege_sysop (pd.DataFrame): The EGE information from raw generation data.
            active_periods (pd.Series): The months each EGE reports values in (unused).
            totals (pd.Series): Each EGE's total generation (unused).

        Returns:
            pd.DataFrame: The fields above, indexed by EGE ID.
        """
        # one row per block, keeping the newest
        latest = df_ege_sysop.drop_duplicates(subset=["id", BLOCK_COL], keep="last")
        units = latest.groupby("id")
        fields = units.agg(
            operator=("operator", "last"),
            facility_name=("plant_name", "last"),
            generation_capacity=("generation_capacity", "sum"),
        )

        # --- ADD ENERGY FIELD(S): fuel_type, fuel_subtype, hybrid_fuel_types
        fields = fields.join(self.fuel_def.map(df=latest.assign(fuel_subtype=None)))

        # --- ADD ENERGY FIELD(S): storage_power (instead of generation_capacity)
        is_storage = fields["fuel_type"] == "storage"
        fields["storage_power"] = fields["generation_capacity"].where(is_storage)
        fields["generation_capacity"] = fields["generation_capacity"].where(~is_storage)

        # --- ADD ENERGY FIELD(S): status
        fields["status"] = self._get_statuses(latest)

        # --- IDs: the blocks' EIC code and MaStR number, where the EGE has a single one
        fields["eic"] = _single_id(units[EIC_COL], EIC_PATTERN)
        fields["mastr"] = _single_id(units[BLOCK_COL], MASTR_PATTERN)

        return fields.reindex(df_ege_locators["id"].dropna().unique())

    def _get_own_ids(self, df_ege_locators: pd.DataFrame) -> dict[str, pd.Series]:
        """Give each EGE's SMARD ID, EIC code and MaStR unit number (energy:entity_ids).

        Args:
            df_ege_locators (pd.DataFrame): The EGEs, with their fields (s. `_get_stac_fields`).

        Returns:
            dict[str, pd.Series]: {"smard": ..., "eic": ..., "mastr": ...}.
        """
        return {
            **super()._get_own_ids(df_ege_locators),
            "eic": df_ege_locators["eic"],
            "mastr": df_ege_locators["mastr"],
        }

    # ------------------------------------------------------------------
    # SECONDARY HELPERS
    # ------------------------------------------------------------------
    def _get_statuses(self, latest: pd.DataFrame) -> pd.Series:
        """Map each EGE's blocks' status to STAC's, a reserve's by its recent generation.

        A unit in grid or capacity reserve, or temporarily closed, is "active" if it
        generated in the RESERVE_ACTIVE_MONTHS up to the latest month processed, else
        "inactive". Blocks of one series with different statuses leave it unknown.

        Args:
            latest (pd.DataFrame): One row per block, with its "id" and "status".

        Returns:
            pd.Series: Each EGE's STAC status (missing where unknown), by its ID.
        """
        recent_from = None
        if self._last_period:
            recent_from = (
                pd.Period(self._last_period, "M") - (RESERVE_ACTIVE_MONTHS - 1)
            ).strftime("%Y-%m")

        by_block = _classify_statuses(latest["status"])
        generated = latest["id"].map(
            lambda i: (
                recent_from is not None
                and self._last_generating.get(i, "") >= recent_from
            )
        )
        by_block = by_block.fillna(generated.map({True: "active", False: "inactive"}))

        statuses = by_block.groupby(latest["id"]).agg(set)
        if (mixed := statuses.map(len) > 1).any():
            logger.warning(
                f"Blocks of one series with different statuses, left unknown: "
                f"{statuses[mixed].to_dict()}"
            )
        return statuses.map(lambda s: next(iter(s)) if len(s) == 1 else None)


def _classify_statuses(statuses: pd.Series) -> pd.Series:
    """Map SMARD's statuses by pattern (s. STATUS_PATTERNS_TO_STAC).

    Args:
        statuses (pd.Series): SMARD's statuses, e.g. 'endgültig stillgelegt 2024 (nach KVBG)'.

    Returns:
        pd.Series: The STAC status, missing where it depends on recent generation.

    Raises:
        DataStructureError: If a status (or a missing one) matches no pattern.
    """
    unknown = set()
    mapped = {}
    for status in statuses.dropna().unique():
        for pattern, stac in STATUS_PATTERNS_TO_STAC:
            if pattern.search(str(status).strip().lower()):
                mapped[status] = stac
                break
        else:
            unknown.add(status)

    if statuses.isna().any():
        unknown.add("<missing>")
    if unknown:
        raise DataStructureError(
            f"Values without a STAC energy:status: {sorted(unknown, key=str)}"
        )
    return statuses.map(mapped).astype(object)


def _single_id(ids: SeriesGroupBy, pattern: str) -> pd.Series:
    """Give each EGE its blocks' ID where they have exactly one valid one.

    Args:
        ids (SeriesGroupBy): The blocks' IDs, grouped by EGE.
        pattern (str): What a valid ID looks like.

    Returns:
        pd.Series: Each EGE's ID, missing where it has none or several.
    """

    def single(block_ids: pd.Series) -> str | None:
        """The one valid ID among a unit's blocks, else None."""
        valid = {i for i in block_ids.dropna().astype(str) if re.fullmatch(pattern, i)}
        return next(iter(valid)) if len(valid) == 1 else None

    return ids.agg(single)
