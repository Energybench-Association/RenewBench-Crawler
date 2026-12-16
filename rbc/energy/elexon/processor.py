"""ELEXON DATA PROCESSOR."""

from datetime import date
from pathlib import Path

import pandas as pd
from loguru import logger

from rbc.config.schema import PublishConfig
from rbc.coordinates.mappings import OPERATOR_METADATA, SYSOP_CODE_COL
from rbc.energy.elexon.downloader import BM_UNITS_DIR, FINAL_RUN_TYPES, RUN_TYPES, TZ
from rbc.energy.elexon.mappings import (
    ENTITY_TYPES_TO_STAC,
    FUELS_TO_STAC,
    MEASUREMENT_TYPES_TO_STAC,
)
from rbc.energy.utils.processing import ZARR_COLS, EnergyProcessor
from rbc.energy.utils.stac.entity import EntityTypeDefiner
from rbc.energy.utils.stac.fuel import FuelTypeDefiner
from rbc.energy.utils.stac.measurement import MeasurementTypeDefiner
from rbc.publish.stac import DatasetInfo
from rbc.utils.errors import DataStructureError, MissingDataError
from rbc.utils.io import load_df_from_file

SOURCE = "elexon"

# Elexon columns
META = OPERATOR_METADATA[SOURCE]
CODE_COL = META["code_col"]  # Elexon's BM unit ID, e.g. 'T_ABRBO-1', '2__AALAB000'
NAME_COL = META["name_col"]  # National Grid's BM unit ID, e.g. 'ABRBO-1' (else missing)
FUEL_COL = META["fuel_col"]  # reference list's fuel type, e.g. 'WIND'
RUN_COL = "settlementRunType"  # settlement run, e.g. 'RF'
DATE_COL = "settlementDate"  # GB local settlement day, e.g. '2024-10-27'
PERIOD_COL = "settlementPeriod"  # half-hour of the day: 1 to 46, 48 or 50
END_COL = (
    "halfHourEndTime"  # the half-hour's end in UTC (naive), e.g. '2024-10-27T00:30:00'
)
STEP = pd.Timedelta(minutes=30)
MWH_TO_MW = 2  # MWh in a half-hour → the half-hour's average power in MW

# Map: Elexon's raw columns → the shared layout's (s. docs/data_sources.md, renamed on loading)
ELEXON_COLUMNS = {"quantity": "value"}

# Map: BM unit reference list's columns → the names the processor uses
REFERENCE_COLUMNS = {
    "elexonBmUnit": CODE_COL,
    "bmUnitName": "bm_unit_name",
    "bmUnitType": "bm_unit_type",
    "fuelType": FUEL_COL,
    "leadPartyName": "operator",
    "generationCapacity": "generation_capacity",
    "nationalGridBmUnit": "national_grid_id",
    "eic": "eic",
}

# STAC Collection details for Elexon, its license and our processing
# The licence's attribution statement, with the year the release is processed in
COPYRIGHT = (
    "Contains BMRS data © Elexon Limited copyright and database right "
    f"{date.today().year}"
)
ELEXON_LICENSE_URL = (
    "https://www.elexon.co.uk/bsc/data/balancing-mechanism-reporting-agent/"
    "copyright-licence-bmrs-data/"
)
ELEXON_DATA_URL = "https://bmrs.elexon.co.uk/api-documentation/endpoint/datasets/B1610"
ELEXON_DATASET = DatasetInfo(
    sysop=SOURCE,
    sysop_long="Elexon (Balancing Mechanism Reporting Service, BMRS)",
    title="Elexon (Great Britain) {tres_verbose} generation per BM unit",
    description=(
        "{Tres_verbose} net generation in MW (the half-hour's average) of each Balancing "
        "Mechanism (BM) unit in Great Britain, from Elexon's metered volumes (B1610, "
        "'Actual Generation Output Per Generation Unit') of the final settlement runs "
        "(RF, DF). BM units include generating units, supplier and virtual lead party "
        "units and interconnector users' units; negative values are net consumption.\n\n"
        f"{COPYRIGHT}, used under Elexon's BMRS data licence ({ELEXON_LICENSE_URL}). "
        "Not endorsed by Elexon.\n\n"
    ),
    license="proprietary",  # Elexon's own licence: not an SPDX ID
    license_url=ELEXON_LICENSE_URL,
    providers=[
        {
            "name": "Elexon Limited",
            "roles": ["producer", "licensor"],
            "url": "https://www.elexon.co.uk",
        },
        {
            "name": "EnergyBench Association",
            "roles": ["processor", "host"],
            "url": "https://www.energybench.org",
        },
    ],
    citation=(
        f"{COPYRIGHT}: Actual Generation Output Per Generation Unit (B1610), "
        f"{ELEXON_DATA_URL}. "
        "Processed and published by the EnergyBench Association, "
        "https://www.energybench.org."
    ),
    lineage=(
        "Processing into Icechunk repositories:\n"
        "- Values: Elexon's metered volumes ('quantity', MWh per half-hour) are doubled "
        "into the half-hour's average power (MW). Only rows of the final settlement runs "
        "(RF, DF) are kept.\n"
        "- Times: the half-hour's UTC start, from Elexon's UTC end time ('halfHourEndTime'), "
        "checked against the GB local settlement day and period.\n\n"
        "Processing into STAC metadata:\n"
        "- Mappings: BM unit types, fuel types and IDs from Elexon's current BM unit list "
        "are mapped to the STAC energy extension's fields.\n"
        "- Locations: found by matching BM unit names to open plant databases (GEM, "
        "osm-powerplants, OpenStreetMap)."
    ),
    values="{Tres_verbose} net generation (MW)",
    countries={"GB": "United Kingdom"},
    continents=["Europe"],
    keywords=["Great Britain", "United Kingdom", "Elexon", "BMRS"],
)


class ElexonProcessor(EnergyProcessor):
    """Elexon data processor (s. `EnergyProcessor`).

    Elexon gives no coordinates: coordinate finding locates all its EGEs (BM units), by
    the names in Elexon's BM unit reference list (s. `_get_own_coordinates`).

    Attributes:
        df_bm_units (pd.DataFrame): Elexon's BM unit reference list, one row per BM unit
            (s. REFERENCE_COLUMNS), indexed by its Elexon ID.
        fuel_def (FuelTypeDefiner): Definer for fuel-related energy STAC values.
        entity_def (EntityTypeDefiner): Definer for entity-related energy STAC values.
        measurement_def (MeasurementTypeDefiner): Definer for measurement_type STAC values.
    """

    DATASET = ELEXON_DATASET
    TZ = TZ  # GB local time: settlement days and periods follow it
    COLUMNS = ELEXON_COLUMNS
    EGE_COLUMNS = [CODE_COL, NAME_COL]
    STAC_DEFAULTS = {  # s. docs/data_sources.md (BM units not in the reference list)
        "entity_type": "unknown",
        "measurement_type": "unknown",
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
        """Initialize the Elexon raw data processor.

        Args:
            input_dir (Path): The directory containing subfolders of Elexon raw data.
            resources_dir (Path): The directory containing resources for coordinate finding.
            output_dir (Path): The output directory for processed energy generation data.
            release (str): The release to write and publish, e.g. "v0.1.0".
            publish_cfg (PublishConfig): Where to publish.
            publish (bool, optional): Whether to publish the repository and the STAC
                records (s. `publish_cfg`). If False, the repository is written into
                `output_dir` and the STAC records only as JSON. Defaults to True.
            periods (list[str] | None, optional): Years, months or days of raw data to
                process, e.g. ["2020", "2024-03"]. Defaults to None, i.e. all raw files.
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
        self.df_bm_units = self._load_bm_units(input_dir)

        # STAC fields for Elexon (s. elexon/mappings.py)
        self.fuel_def = FuelTypeDefiner(FUELS_TO_STAC)
        self.entity_def = EntityTypeDefiner(SOURCE, ENTITY_TYPES_TO_STAC)
        self.measurement_def = MeasurementTypeDefiner(MEASUREMENT_TYPES_TO_STAC)

    # ------------------------------------------------------------------
    # HOOKS (s. EnergyProcessor)
    # ------------------------------------------------------------------
    def _get_own_coordinates(self, df_ege_sysop: pd.DataFrame) -> pd.DataFrame:
        """Give the BM units the names and fuels of Elexon's reference list to match by.

        Elexon gives no coordinates. Coordinate finding matches each BM unit by its name
        in the reference list ('bmUnitName', e.g. 'Aberdare Power Station'), else its
        National Grid ID, else its Elexon ID, and checks it by the list's fuel type.

        Args:
            df_ege_sysop (pd.DataFrame): The distinct EGE rows of a run (s. `Run.df`).

        Returns:
            pd.DataFrame: The rows, with the names to match by in NAME_COL and the fuel
                type in FUEL_COL.
        """
        ref = self.df_bm_units.reindex(df_ege_sysop[CODE_COL])
        ref.index = df_ege_sysop.index
        names = ref["bm_unit_name"].astype("string")
        names = names.fillna(df_ege_sysop[NAME_COL].astype("string"))
        return df_ege_sysop.assign(
            **{
                NAME_COL: names.fillna(df_ege_sysop[CODE_COL].astype("string")),
                FUEL_COL: ref[FUEL_COL],
            }
        )

    def _clean_file(
        self, df_eg: pd.DataFrame, period: str
    ) -> tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
        """Keep only the rows of final settlement runs (s. FINAL_RUN_TYPES).

        The downloader saves only final days, so others are kept out for review here, in
        case raw files came from elsewhere. An unknown run type stops processing.

        Args:
            df_eg (pd.DataFrame): A raw CSV's rows, in layout names, with their "id".
            period (str): The settlement day the CSV holds, e.g. '2024-10-27'.

        Returns:
            tuple[pd.DataFrame, dict[str, pd.DataFrame]]: The final runs' rows, and the
                other runs' rows for review ("non_final_run_rows").

        Raises:
            DataStructureError: If a run type is missing or unknown.
        """
        runs = df_eg[RUN_COL].astype("string")
        if unknown := sorted(set(runs.fillna("<missing>")) - set(RUN_TYPES)):
            raise DataStructureError(f"Unknown settlement run types: {unknown}")

        final = runs.isin(FINAL_RUN_TYPES)
        if not final.all():
            logger.warning(
                f"{period}: {int((~final).sum())} rows of non-final settlement runs "
                f"{sorted(set(runs[~final]))} kept out of the data."
            )
        return df_eg[final], {"non_final_run_rows": df_eg[~final]}

    def _prepare_for_zarr(
        self, df_eg: pd.DataFrame, day: str
    ) -> tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
        """Bring one raw CSV (one settlement day) into the shared layout for the repository.

        Return a df with columns ZARR_COLS ("id", "timestamp", and "value"):
        - "id": get from global helper
        - "timestamp": the half-hour's UTC start (s. `_half_hours_to_utc`)
        - "value": "quantity" (MWh in the half-hour) x 2 = the half-hour's average in MW

        Elexon reports one row per BM unit and half-hour, so no values are combined.

        Args:
            df_eg (pd.DataFrame): A raw CSV's final rows, with their EGE's global 'id'.
            day (str): The settlement day the CSV holds, e.g. '2024-10-27'.

        Returns:
            tuple[pd.DataFrame, dict[str, pd.DataFrame]]: The generation data in the
                ZARR_COLS layout (UTC tz-aware), and no rows kept out.
        """
        df_zarr = df_eg.assign(
            timestamp=self._half_hours_to_utc(df_eg, day),
            value=pd.to_numeric(df_eg["value"]) * MWH_TO_MW,
        )
        return df_zarr.reindex(columns=ZARR_COLS), {}

    @staticmethod
    def _half_hours_to_utc(df_eg: pd.DataFrame, day: str) -> pd.Series:
        """Give each row's half-hour UTC start, checked against its settlement period.

        Elexon gives the half-hour's end in UTC ('halfHourEndTime', naive). Settlement
        period n of a GB local day starts (n - 1) half-hours after its local midnight, so
        DST change days have 46 or 50 periods.

        Args:
            df_eg (pd.DataFrame): A raw CSV's rows with 'settlementDate',
                'settlementPeriod' and 'halfHourEndTime'.
            day (str): The settlement day the CSV holds, e.g. '2024-10-27'.

        Returns:
            pd.Series: The half-hours' UTC start (tz-aware).

        Raises:
            DataStructureError: If a row lies on another settlement day, or its end time
                doesn't match its settlement period.
        """
        if (df_eg[DATE_COL].astype("string") != day).any():
            raise DataStructureError(f"'{DATE_COL}' outside the day {day}.")

        start = pd.to_datetime(df_eg[END_COL]).dt.tz_localize("UTC") - STEP
        midnight = pd.Timestamp(day).tz_localize(TZ).tz_convert("UTC")
        periods = pd.to_numeric(df_eg[PERIOD_COL])
        expected = midnight + pd.to_timedelta((periods - 1) * 30, unit="min")
        if (wrong := start != expected).any():
            raise DataStructureError(
                f"{int(wrong.sum())} '{END_COL}' don't match their settlement period, e.g. "
                f"{df_eg.loc[wrong, [PERIOD_COL, END_COL]].head(3).to_dict('records')}."
            )
        return start

    def _get_stac_fields(
        self,
        df_ege_locators: pd.DataFrame,
        df_ege_sysop: pd.DataFrame,
        active_periods: pd.Series,
        totals: pd.Series,
    ) -> pd.DataFrame:
        """Give each EGE's Elexon-specific STAC fields (the rest: s. `EnergyProcessor`).

        All from Elexon's BM unit reference list, by the EGE's Elexon ID:
        - "entity_type", "measurement_type": the BM unit type's (s. ENTITY_TYPES_TO_STAC,
          MEASUREMENT_TYPES_TO_STAC), e.g. "unit" and "net_output" for transmission (T)
          and embedded (E) units
        - "fuel_type", "fuel_subtype", "hybrid_fuel_types": 'fuelType' mapped to STAC's
          vocabulary (s. FUELS_TO_STAC), "unknown" where the list gives none
        - "operator": the lead party, "generation_capacity": the list's (MW)
        - "national_grid_id", "eic": further IDs (for `_get_own_ids`)
        BM units not in the list (no longer registered) get only STAC_DEFAULTS.

        Args:
            df_ege_locators (pd.DataFrame): The EGEs as coordinate finding returned them,
                once per "id" with "entity_name".
            df_ege_sysop (pd.DataFrame): The EGE information from raw generation data.
            active_periods (pd.Series): The days each EGE reports values in, by its ID.
            totals (pd.Series): Each EGE's total generation, by its ID.

        Returns:
            pd.DataFrame: The fields above, indexed by EGE ID.
        """
        codes = df_ege_locators.set_index("id")[SYSOP_CODE_COL].astype("string")
        ref = self.df_bm_units.reindex(codes)
        ref.index = codes.index
        fields = ref[["operator", "generation_capacity", "national_grid_id", "eic"]]
        fields = fields.assign(
            generation_capacity=pd.to_numeric(fields["generation_capacity"])
        )

        # --- ADD ENERGY FIELD(S): fuel_type, fuel_subtype, hybrid_fuel_types
        df_fuels = pd.DataFrame(
            {"id": codes.index, "fuel_type": ref[FUEL_COL].values, "fuel_subtype": None}
        )
        fields = fields.join(self.fuel_def.map(df=df_fuels))

        # --- ADD ENERGY FIELD(S): entity_type, measurement_type
        fields["entity_type"] = self.entity_def.map(ref["bm_unit_type"])
        fields["measurement_type"] = self.measurement_def.map(ref["bm_unit_type"])
        if missing := int(ref["bm_unit_type"].isna().sum()):
            logger.info(
                f"{missing} EGEs aren't in Elexon's current BM unit list: their entity "
                f"and measurement types stay '{self.STAC_DEFAULTS['entity_type']}'."
            )
        return fields

    def _get_own_ids(self, df_ege_locators: pd.DataFrame) -> dict[str, pd.Series]:
        """Give each EGE's Elexon ID, National Grid ID and EIC (energy:entity_ids).

        Args:
            df_ege_locators (pd.DataFrame): The EGEs, with their fields (s. `_get_stac_fields`).

        Returns:
            dict[str, pd.Series]: {"elexon": ..., "national_grid": ..., "eic": ...}.
        """
        return {
            **super()._get_own_ids(df_ege_locators),
            "national_grid": df_ege_locators["national_grid_id"],
            "eic": df_ege_locators["eic"],
        }

    # ------------------------------------------------------------------
    # HELPERS
    # ------------------------------------------------------------------
    @staticmethod
    def _load_bm_units(input_dir: Path) -> pd.DataFrame:
        """Load the latest BM unit reference list the downloader saved (s. BM_UNITS_DIR).

        Args:
            input_dir (Path): The directory containing the Elexon raw data.

        Returns:
            pd.DataFrame: One row per BM unit with its Elexon ID (s. REFERENCE_COLUMNS),
                indexed by that ID.

        Raises:
            MissingDataError: If no reference list was downloaded.
            DataStructureError: If the list misses a column the processor uses.
        """
        paths = sorted(Path(input_dir, BM_UNITS_DIR).glob("bmunits_*.csv"))
        if not paths:
            raise MissingDataError(
                f"No Elexon BM unit list in {Path(input_dir, BM_UNITS_DIR)}: run the "
                "downloader first."
            )
        logger.info(f"Loading Elexon BM unit list: {paths[-1]}")

        df = load_df_from_file(paths[-1], dtype=str)
        if missing := sorted(set(REFERENCE_COLUMNS) - set(df.columns)):
            raise DataStructureError(f"Elexon BM unit list misses columns {missing}.")

        df = df.rename(columns=REFERENCE_COLUMNS)[list(REFERENCE_COLUMNS.values())]
        df = df.dropna(subset=[CODE_COL]).drop_duplicates(subset=[CODE_COL])
        return df.set_index(CODE_COL)
