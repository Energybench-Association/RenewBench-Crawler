"""RTE DATA PROCESSOR."""

from pathlib import Path

import pandas as pd
from loguru import logger

from rbc.config.schema import PublishConfig
from rbc.coordinates.mappings import OPERATOR_METADATA, SYSOP_CODE_COL
from rbc.energy.rte.mappings import FUELS_TO_STAC, PRODUCTION_TYPES
from rbc.energy.utils.processing import ZARR_COLS, EnergyProcessor
from rbc.energy.utils.stac.fuel import FuelTypeDefiner
from rbc.energy.utils.temporal import get_period_bounds
from rbc.publish.stac import DatasetInfo
from rbc.utils.errors import DataStructureError

SOURCE = "rte"

# RTE columns
META = OPERATOR_METADATA[SOURCE]
CODE_COL = META["code_col"]  # the unit's EIC code (ENTSO-E's ID of the generation unit)
STEP = pd.Timedelta(hours=1)  # each value's interval (start to end)

# Map: RTE's raw columns → the shared layout's (s. docs/data_sources.md, renamed on loading)
RTE_COLUMNS = {
    "start_date": "timestamp",
    "production_type": "fuel_type",
}

# STAC Collection details for RTE, its terms of use and our processing
RTE_DATA_URL = (
    "https://data.rte-france.com/catalog/-/api/generation/Actual-Generation/v1.1"
)
RTE_TERMS_URL = "https://data.rte-france.com/cgu"
RTE_DATASET = DatasetInfo(
    sysop=SOURCE,
    sysop_long="Réseau de Transport d'Électricité (RTE)",
    title="RTE (France) {tres_verbose} generation per unit",
    description=(
        "{Tres_verbose} net generation in MW (the hour's average, as injected into the "
        "grid) of each generating unit RTE reports individually in France (incl. pumped "
        "storage and batteries, whose charging counts as negative), "
        "as published by Réseau de Transport d'Électricité (RTE) through the "
        "'actual_generations_per_unit' resource of its Actual Generation API.\n\n"
        "Public data under RTE's terms of use (Conditions Générales d'Utilisation, "
        "art. 9), which allow reuse naming the source: RTE "
        f"({RTE_DATA_URL}). Its values are unchanged, only reformatted (s. lineage). "
        "Not endorsed by RTE.\n\n"
    ),
    license="proprietary",
    license_url=RTE_TERMS_URL,
    providers=[
        {
            "name": "Réseau de Transport d'Électricité (RTE)",
            "roles": ["producer", "licensor"],
            "url": "https://www.rte-france.com",
        },
        {
            "name": "EnergyBench Association",
            "roles": ["processor", "host"],
            "url": "https://www.energybench.org",
        },
    ],
    citation=(
        "Réseau de Transport d'Électricité (RTE), France: actual generation per unit "
        f"(Actual Generation API, actual_generations_per_unit), {RTE_DATA_URL}. "
        "Processed and published by the EnergyBench Association, "
        "https://www.energybench.org."
    ),
    lineage=(
        "Processing into Icechunk repositories:\n"
        "- Values: RTE's hourly values (MW) are kept as reported, negative ones "
        "included, missing ones stay missing. Each month was downloaded at least six "
        "months after it ended, as RTE revises values for months and serves only the "
        "latest.\n"
        "- Times: RTE's interval starts, given in French local time with their UTC "
        "offset, in UTC. RTE gives no value for the first of the two hours the clocks "
        "repeat in autumn, so that hour stays missing.\n\n"
        "Processing into STAC metadata:\n"
        "- Mappings: production types and EIC codes are mapped to the STAC energy "
        "extension's fields; a unit whose production type changed has its latest.\n"
        "- Locations: found by the units' EIC codes in ENTSO-E's EIC directory and open "
        "plant databases (GEM, powerplantmatching), else by matching unit names to them "
        "and OpenStreetMap."
    ),
    values="{Tres_verbose} net generation (MW)",
    countries={"FR": "France"},
    continents=["Europe"],
    keywords=["France", "RTE"],
)


class RteProcessor(EnergyProcessor):
    """RTE data processor (s. `EnergyProcessor`).

    RTE has no registry of its own: coordinate finding locates all its units, by their
    EIC codes first (ENTSO-E's pipeline, s. OPERATOR_METADATA).

    Attributes:
        fuel_def (FuelTypeDefiner): Definer for fuel-related energy STAC values.
    """

    DATASET = RTE_DATASET
    TZ = "Europe/Paris"  # the raw files hold French months (s. RteDownloader)
    COLUMNS = RTE_COLUMNS
    EGE_COLUMNS = [CODE_COL, "fuel_type"]
    STAC_DEFAULTS = {  # s. docs/data_sources.md
        "entity_type": "unit",  # a generating unit ('groupe de production')
        "measurement_type": "net_output",  # net generation injected into the grid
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
        """Initialize the RTE raw data processor.

        Args:
            input_dir (Path): The directory containing subfolders of RTE raw data.
            resources_dir (Path): The directory containing resources for coordinate finding.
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

        # STAC fields for RTE (s. rte/mappings.py)
        self.fuel_def = FuelTypeDefiner(FUELS_TO_STAC)

    # ------------------------------------------------------------------
    # HOOKS (s. EnergyProcessor)
    # ------------------------------------------------------------------
    def _clean_file(
        self, df_eg: pd.DataFrame, period: str
    ) -> tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
        """Check that a raw CSV holds only production types the processor knows.

        A production type decides a unit's fuel (FUELS_TO_STAC), so a new one must be
        classified there before it is used.

        Args:
            df_eg (pd.DataFrame): A raw CSV's rows, in layout names, with their "id".
            period (str): The local month the CSV holds, e.g. '2025-07'.

        Returns:
            tuple[pd.DataFrame, dict[str, pd.DataFrame]]: The rows, unchanged, and no
                rows kept out.

        Raises:
            DataStructureError: If a production type is missing or unknown.
        """
        types = set(df_eg["fuel_type"].fillna("<missing>"))
        if unknown := types - PRODUCTION_TYPES:
            raise DataStructureError(
                f"Production types without a STAC fuel: {sorted(unknown)}"
            )
        return df_eg, {}

    def _prepare_for_zarr(
        self, df_eg: pd.DataFrame, month: str
    ) -> tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
        """Bring one raw CSV (one local month) into the shared layout for the repository.

        Return a df with columns ZARR_COLS ("id", "timestamp", and "value"):
        - "id": get from global helper (by the unit's EIC code)
        - "timestamp": "start_date" (local time with its UTC offset) in UTC
        - "value": RTE's value (MW: the hour's average net generation), as is

        RTE reports one row per unit and hour, so no values are combined. Its UTC
        offsets place every hour, also around DST changes.

        Args:
            df_eg (pd.DataFrame): A raw CSV's rows, with their EGE's global 'id'.
            month (str): The local month the CSV holds, e.g. '2025-10'.

        Returns:
            tuple[pd.DataFrame, dict[str, pd.DataFrame]]: The generation data in the
                ZARR_COLS layout (UTC tz-aware), and no rows kept out.

        Raises:
            DataStructureError: If an interval isn't an hour or lies outside the month.
        """
        start = pd.to_datetime(df_eg["timestamp"], utc=True)
        end = pd.to_datetime(df_eg["end_date"], utc=True)
        if (not_hourly := (end - start) != STEP).any():
            raise DataStructureError(
                f"{int(not_hourly.sum())} intervals aren't an hour long, e.g. "
                f"{df_eg.loc[not_hourly, ['timestamp', 'end_date']].head(3).to_dict('records')}."
            )

        first, following = get_period_bounds(month, self.TZ)
        if not start.between(first, following, inclusive="left").all():
            raise DataStructureError("Hours outside the local month.")

        df_zarr = df_eg.assign(timestamp=start).reindex(columns=ZARR_COLS)
        return df_zarr, {}

    def _get_stac_fields(
        self,
        df_ege_locators: pd.DataFrame,
        df_ege_sysop: pd.DataFrame,
        active_periods: pd.Series,
        totals: pd.Series,
    ) -> pd.DataFrame:
        """Give each EGE's RTE-specific STAC fields (the rest: s. `EnergyProcessor`).

        - "fuel_type", "fuel_subtype": the latest "production_type" mapped to STAC's
          vocabulary (s. FUELS_TO_STAC); a unit whose type changed (e.g. a coal unit
          converted to gas) is not a hybrid
        - "entity_type", "measurement_type": defaults (s. STAC_DEFAULTS)
        RTE provides no operator, capacity or status, so these stay empty.

        Args:
            df_ege_locators (pd.DataFrame): The EGEs as coordinate finding returned them,
                once per "id" with "entity_name".
            df_ege_sysop (pd.DataFrame): The EGE information from raw generation data.
            active_periods (pd.Series): The months each EGE reports values in (unused).
            totals (pd.Series): Each EGE's total generation (unused).

        Returns:
            pd.DataFrame: The fields above, indexed by EGE ID.
        """
        changed = df_ege_sysop.groupby("id")["fuel_type"].nunique() > 1
        if changed.any():
            logger.info(
                f"{int(changed.sum())} units changed their production type, the latest "
                f"kept: {sorted(changed.index[changed])}"
            )

        latest = df_ege_sysop.drop_duplicates(subset="id", keep="last")
        fields = self.fuel_def.map(df=latest.assign(fuel_subtype=None))
        return fields.reindex(df_ege_locators["id"].dropna().unique())

    def _get_own_ids(self, df_ege_locators: pd.DataFrame) -> dict[str, pd.Series]:
        """Give each EGE's RTE ID, which is its EIC code (energy:entity_ids).

        Both are given, as other operators' units (e.g. SMARD's) name theirs "eic" too.

        Args:
            df_ege_locators (pd.DataFrame): The EGEs, with their fields (s. `_get_stac_fields`).

        Returns:
            dict[str, pd.Series]: {"rte": ..., "eic": ...}.
        """
        own = super()._get_own_ids(df_ege_locators)
        return {**own, "eic": self._codes_as_text(df_ege_locators[SYSOP_CODE_COL])}
