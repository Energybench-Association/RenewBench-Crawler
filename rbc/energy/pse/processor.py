"""PSE DATA PROCESSOR."""

from pathlib import Path
from typing import ClassVar

import pandas as pd
from loguru import logger

from rbc.config.schema import PublishConfig
from rbc.coordinates.load import Run
from rbc.coordinates.mappings import OPERATOR_METADATA, SYSOP_CODE_COL
from rbc.coordinates.utils.values import normalize_name
from rbc.energy.pse.downloader import LEGACY_HOURS
from rbc.energy.pse.mappings import MEASUREMENT_TYPES_TO_STAC, OPERATING_MODES
from rbc.energy.utils.processing import ZARR_COLS, EnergyProcessor
from rbc.energy.utils.stac.measurement import MeasurementTypeDefiner
from rbc.energy.utils.temporal import get_period_bounds
from rbc.publish.stac import DatasetInfo
from rbc.utils.errors import DataStructureError
from rbc.utils.io import load_df_from_file

SOURCE = "pse"

# PSE columns
META = OPERATOR_METADATA[SOURCE]
CODE_COL = META["code_col"]  # 'resource_code': the unit's code, e.g. 'BEL 2-02'
NAME_COL = META["name_col"]  # 'power_plant': the unit's plant, e.g. 'Bełchatów'
MODE_COL = (
    "operating_mode"  # 'Generacja' (generation) or 'Pobór'/'Pompowanie' (pumping)
)
PUMPING_SUFFIX = " pumping"  # a pumping mode's EGE: its unit's code + this

API_STEP = pd.Timedelta(minutes=15)  # gen-jw's interval; 'dtime_utc' is its end

# STAC Collection details for PSE, its license and our processing
PSE_REUSE_URL = "https://www.pse.pl/bip/ponowne-wykorzystanie-informacji-publicznej"
PSE_DATASET = DatasetInfo(
    sysop=SOURCE,
    sysop_long="Polskie Sieci Elektroenergetyczne S.A. (PSE)",
    title="PSE (Poland) {tres_verbose} generation per generating unit",
    description=(
        "{Tres_verbose} generation in MW of each generating unit of 100 MW or more "
        "with an EIC code in Poland's power system (KSE), as published by Polskie Sieci "
        "Elektroenergetyczne S.A. (PSE) in its daily report 'Generacja mocy jednostek "
        "wytwórczych': net values through its report API (api.raporty.pse.pl, 15-minute, "
        "from 14 June 2024), gross values through the report's former CSV export on "
        "www.pse.pl (hourly, 2015 to 13 June 2024). A pumped-storage unit's pumping is "
        "its own entity ('<code> pumping').\n\n"
        "Information obtained from www.pse.pl as published at the publication times "
        "PSE gives with each row ('publication_ts', kept in the raw data). The "
        "information was processed in whole or in part (s. lineage). Reused under PSE's "
        f"conditions for the reuse of public sector information ({PSE_REUSE_URL}), which "
        "allow commercial and non-commercial reuse.\n\n"
    ),
    license="proprietary",  # PSE's own reuse conditions, no named license
    license_url=PSE_REUSE_URL,
    providers=[
        {
            "name": "Polskie Sieci Elektroenergetyczne S.A. (PSE)",
            "roles": ["producer", "licensor"],
            "url": "https://www.pse.pl",
        },
        {
            "name": "EnergyBench Association",
            "roles": ["processor", "host"],
            "url": "https://www.energybench.org",
        },
    ],
    citation=(
        "Polskie Sieci Elektroenergetyczne S.A. (PSE), Poland: generation per generating "
        "unit (Generacja mocy jednostek wytwórczych), https://raporty.pse.pl. "
        "Information obtained from www.pse.pl and processed in whole or in part by the "
        "EnergyBench Association, https://www.energybench.org."
    ),
    lineage=(
        "Processing into Icechunk repositories:\n"
        "- Values: PSE's values are kept as reported (MW), missing ones stay missing. A "
        "pumped-storage unit's generation and pumping rows become two entities.\n"
        "- Times: 15-minute data from PSE's UTC interval ends ('dtime_utc') to interval "
        "starts; hourly data from the local hour columns (Europe/Warsaw, in time order "
        "incl. the hour the clocks repeat) to UTC hour starts.\n\n"
        "Processing into STAC metadata:\n"
        "- Mappings: units and their plants to the STAC energy extension's fields; PSE "
        "states no fuels (fuel type 'unknown').\n"
        "- Locations: found by matching plant names to open plant databases (GEM, "
        "osm-powerplants, OpenStreetMap)."
    ),
    values="{Tres_verbose} generation (MW)",
    countries={"PL": "Poland"},
    continents=["Europe"],
    keywords=["Poland", "PSE"],
)


class PseProcessor(EnergyProcessor):
    """PSE data processor (s. `EnergyProcessor`).

    PSE has no registry with coordinates: coordinate finding locates all its EGEs by
    their plant names. Each unit (and, for pumped storage, its pumping) is one EGE.

    Attributes:
        measurement_def (MeasurementTypeDefiner): Definer for measurement_type STAC values.
        run_name (str | None): The run being processed, e.g. "15min".
        pumping_codes (set[str]): The run's units that report a pumping mode.
    """

    DATASET = PSE_DATASET
    TZ = "Europe/Warsaw"  # Poland's time zone (legacy report: local hours w DST)
    COLUMNS: ClassVar[dict[str, str]] = {}  # PSE's raw layout already names "value"
    EGE_COLUMNS = [CODE_COL, MODE_COL]
    STAC_DEFAULTS = {  # s. docs/data_sources.md
        "entity_type": "unit",  # a generating unit ('jednostka wytwórcza')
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
        """Initialize the PSE raw data processor.

        Args:
            input_dir (Path): The directory containing subfolders of PSE raw data.
            resources_dir (Path): The directory containing resources for coordinate finding.
            output_dir (Path): The output directory for processed energy generation data.
            release (str): The release to write and publish, e.g. "v0.1.0".
            publish_cfg (PublishConfig): Where to publish.
            publish (bool, optional): Whether to publish the repository and the STAC
                records (s. `publish_cfg`). If False, the repository is written into
                `output_dir` and the STAC records only as JSON. Defaults to True.
            periods (list[str] | None, optional): Years, months or days of raw data to
                process, e.g. ["2025", "2024-07"]. Defaults to None, i.e. all raw files.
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

        # definitions for PSE (s. pse/mappings.py)
        self.measurement_def = MeasurementTypeDefiner(MEASUREMENT_TYPES_TO_STAC)
        self.run_name: str | None = None
        self.pumping_codes: set[str] = set()

    def _process_run(self, run: Run) -> None:
        """Process one run (s. `EnergyProcessor`), knowing its units that pump.

        A pumping mode is an EGE of its own (s. `_get_own_coordinates`), so the run's
        units with one are read from its files first.

        Args:
            run (Run): The run's EGE rows and raw files.
        """
        self.run_name = run.name
        self.pumping_codes = set()
        for path in run.files:
            df = load_df_from_file(path, usecols=[CODE_COL, MODE_COL]).drop_duplicates()
            pumping = self._modes(df[MODE_COL]) == "pumping"
            self.pumping_codes.update(df.loc[pumping, CODE_COL])
        super()._process_run(run)

    # ------------------------------------------------------------------
    # HOOKS (s. EnergyProcessor)
    # ------------------------------------------------------------------
    def _get_own_coordinates(self, df_ege_sysop: pd.DataFrame) -> pd.DataFrame:
        """Add an EGE for each unit's pumping mode to the run's EGE rows.

        PSE has no coordinates of its own: coordinate finding locates the pumping EGE by
        its plant's name, as its unit.

        Args:
            df_ege_sysop (pd.DataFrame): The distinct EGE rows of a run (s. `Run.df`).

        Returns:
            pd.DataFrame: The rows, with one more per unit with a pumping mode (its code
                + PUMPING_SUFFIX).
        """
        pumping = df_ege_sysop[df_ege_sysop[CODE_COL].isin(self.pumping_codes)]
        pumping = pumping.assign(**{CODE_COL: pumping[CODE_COL] + PUMPING_SUFFIX})
        return pd.concat([df_ege_sysop, pumping], ignore_index=True)

    def _clean_file(
        self, df_eg: pd.DataFrame, period: str
    ) -> tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
        """Give a raw CSV's pumping rows their own EGE, after checking all modes are known.

        Args:
            df_eg (pd.DataFrame): A raw CSV's rows, in layout names, with their "id".
            period (str): The local day the CSV holds, e.g. '2025-07-01'.

        Returns:
            tuple[pd.DataFrame, dict[str, pd.DataFrame]]: The rows, pumping ones with
                their own code and "id", and no rows kept out.

        Raises:
            DataStructureError: If a mode is missing or unknown (s. OPERATING_MODES).
        """
        pumping = self._modes(df_eg[MODE_COL]) == "pumping"
        df_eg = df_eg.copy()
        df_eg.loc[pumping, CODE_COL] = df_eg.loc[pumping, CODE_COL] + PUMPING_SUFFIX
        df_eg["id"] = self._get_global_ids(codes=df_eg[CODE_COL], names=df_eg[NAME_COL])
        return df_eg, {}

    def _prepare_for_zarr(
        self, df_eg: pd.DataFrame, day: str
    ) -> tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
        """Bring one raw CSV (one local day) into the shared layout for the repository.

        Return a df with columns ZARR_COLS ("id", "timestamp", and "value"):
        - "id": get from global helper (a pumping mode: its own, s. `_clean_file`)
        - "timestamp": the interval's start in UTC (s. `_api_times`, `_legacy_times`)
        - "value": "value" (MW) as reported, missing ones kept

        Args:
            df_eg (pd.DataFrame): A raw CSV's rows, with their EGE's global 'id'.
            day (str): The local day the CSV holds, e.g. '2025-01-01'.

        Returns:
            tuple[pd.DataFrame, dict[str, pd.DataFrame]]: The generation data in the
                ZARR_COLS layout (UTC tz-aware), and no rows kept out.

        Raises:
            DataStructureError: If a row is of another day.
        """
        if (df_eg["business_date"].astype(str) != day).any():
            raise DataStructureError(
                f"'business_date' other than the file's day {day}."
            )

        if "dtime_utc" in df_eg:  # gen-jw (API)
            utc = self._api_times(df_eg["dtime_utc"], day)
        else:  # legacy report (CSV export)
            utc = self._legacy_times(df_eg, day)

        df_zarr = df_eg.assign(timestamp=utc).reindex(columns=ZARR_COLS)
        return df_zarr.dropna(subset=["timestamp"]), {}

    def _api_times(self, dtime_utc: pd.Series, day: str) -> pd.Series:
        """Place `gen-jw` rows' intervals by their start in UTC.

        PSE gives each 15-minute interval's end in UTC ('dtime_utc', e.g. '2024-12-31
        23:15:00' for the local interval 00:00-00:15 on 1 January).

        Args:
            dtime_utc (pd.Series): The rows' interval ends in UTC (naive).
            day (str): The local day the CSV holds, e.g. '2025-01-01'.

        Returns:
            pd.Series: The interval starts in UTC (tz-aware).

        Raises:
            DataStructureError: If an interval lies outside the day.
        """
        start = pd.to_datetime(dtime_utc).dt.tz_localize("UTC") - API_STEP
        day_start, day_end = get_period_bounds(day, self.TZ)
        if ((start < day_start) | (start >= day_end)).any():
            raise DataStructureError(f"'dtime_utc' outside the day {day}.")
        return start

    def _legacy_times(self, df_eg: pd.DataFrame, day: str) -> pd.Series:
        """Place legacy report rows' hours by their start in UTC.

        The report's hour columns run in time order over the local day: "1" to "24", with
        "2A" after "2" on the day the clocks are set back (25 hours). On the day they are
        set forward (23 hours), "2" is empty and left out. The n-th hour of the day starts
        n-1 hours after the day's start (local midnight in UTC).

        Args:
            df_eg (pd.DataFrame): A raw CSV's rows, with "hour" and "value".
            day (str): The local day the CSV holds, e.g. '2023-10-29'.

        Returns:
            pd.Series: The hours' starts in UTC (tz-aware), NaT for the empty "2" on a
                23-hour day.

        Raises:
            DataStructureError: If an hour doesn't exist on that day, or the "2" of a
                23-hour day holds values.
        """
        day_start, day_end = get_period_bounds(day, self.TZ)
        n_hours = int((day_end - day_start) / pd.Timedelta(hours=1))
        hours = [h for h in LEGACY_HOURS if h != "2A" or n_hours == 25]
        skipped = {"2"} if n_hours == 23 else set()
        order = {h: i for i, h in enumerate(h for h in hours if h not in skipped)}

        labels = df_eg["hour"].astype(str)
        if unknown := sorted(set(labels) - set(order) - skipped):
            raise DataStructureError(f"Hours {unknown} don't exist on {day}.")
        if df_eg.loc[labels.isin(skipped), "value"].notna().any():
            raise DataStructureError(f"The hour the clocks skip on {day} has values.")

        offsets = pd.to_timedelta(labels.map(order), unit="h")
        logger.debug(f"{day}: {n_hours} hours, hour columns {list(order)}.")
        return day_start + offsets

    def _get_stac_fields(
        self,
        df_ege_locators: pd.DataFrame,
        df_ege_sysop: pd.DataFrame,
        active_periods: pd.Series,
        totals: pd.Series,
    ) -> pd.DataFrame:
        """Give each EGE's PSE-specific STAC fields (the rest: s. `EnergyProcessor`).

        - "entity_name": the plant's name and the unit's code, e.g. "Bełchatów BEL 2-02"
          (+ " (pumping)" for a pumping mode)
        - "entity_type": "unit" (s. STAC_DEFAULTS)
        - "facility_name": the unit's plant ('power_plant')
        - "fuel_type": "unknown", as PSE states no fuels
        - "measurement_type": the run's (s. MEASUREMENT_TYPES_TO_STAC): "net_output" for
          gen-jw (15 min), "gross_output" for the legacy report (1h)
        PSE provides no operator, capacity or status, so these stay empty.

        Args:
            df_ege_locators (pd.DataFrame): The EGEs as coordinate finding returned them,
                once per "id" with "entity_name".
            df_ege_sysop (pd.DataFrame): The EGE information from raw generation data.
            active_periods (pd.Series): The days each EGE reports values in, by its ID.
            totals (pd.Series): Each EGE's total generation, by its ID.

        Returns:
            pd.DataFrame: The fields above, indexed by EGE ID.
        """
        df_ege = df_ege_locators.set_index("id")
        codes = df_ege[SYSOP_CODE_COL].astype("string")
        units = codes.str.removesuffix(PUMPING_SUFFIX)
        pumping = codes.str.endswith(PUMPING_SUFFIX)

        fields = pd.DataFrame(index=df_ege.index)
        suffix = pumping.map({True: " (pumping)", False: ""})
        fields["entity_name"] = df_ege["entity_name"] + " " + units + suffix
        fields["facility_name"] = df_ege["entity_name"]
        fields["fuel_type"] = "unknown"
        fields["measurement_type"] = self.measurement_def.map(
            pd.Series(self.run_name, index=fields.index), required=True
        )
        return fields

    def _get_own_ids(self, df_ege_locators: pd.DataFrame) -> dict[str, pd.Series]:
        """Give each EGE's PSE unit code (energy:entity_ids), a pumping mode's its unit's.

        Args:
            df_ege_locators (pd.DataFrame): The EGEs, with their fields (s. `_get_stac_fields`).

        Returns:
            dict[str, pd.Series]: {"pse": ...}, e.g. "ZRN_4-01".
        """
        codes = df_ege_locators[SYSOP_CODE_COL].astype("string")
        return {SOURCE: codes.str.removesuffix(PUMPING_SUFFIX)}

    # ------------------------------------------------------------------
    # HELPERS
    # ------------------------------------------------------------------
    @staticmethod
    def _modes(raw_modes: pd.Series) -> pd.Series:
        """Map PSE's operating modes to "generation" or "pumping" (s. OPERATING_MODES).

        Args:
            raw_modes (pd.Series): PSE's modes, e.g. 'Generacja', 'Pobór'.

        Returns:
            pd.Series: The modes.

        Raises:
            DataStructureError: If a mode is missing or unknown, listing all of them.
        """
        modes = raw_modes.map(OPERATING_MODES)
        if unknown := sorted(set(raw_modes[modes.isna()].fillna("<missing>")), key=str):
            raise DataStructureError(f"Unknown PSE operating modes: {unknown}")
        return modes

    @classmethod
    def _get_global_ids(cls, codes: pd.Series | None, names: pd.Series) -> pd.Series:
        """Give EGEs their global IDs (s. `EnergyProcessor`), keeping PSE's underscores.

        PSE writes codes with a space or an underscore (e.g. 'ZRN 4-01' in the legacy
        report, 'ZRN_4-01' in gen-jw), and gen-jw has both spellings for different series
        (e.g. 'POL 2-02', 'POL_2-02' on 2024-06-14). So an underscore stays in the ID
        (e.g. "pse-pol_2-02"), where the shared one would make both "pse-pol-2-02".

        Args:
            codes (pd.Series | None): The EGEs' codes (e.g. 'ZRN_4-01 pumping').
            names (pd.Series): The EGEs' names.

        Returns:
            pd.Series: The EGEs' global IDs (e.g. "pse-zrn_4-01-pumping").

        Raises:
            ValueError: If two keys give the same ID (e.g. 'BEL 2-02', 'BEL-2-02').
        """
        if codes is None:
            codes = pd.Series(pd.NA, index=names.index)
        keys = cls._codes_as_text(codes).fillna(names.astype("string"))
        lookup = {
            key: f"{SOURCE}-"
            + "_".join(
                normalize_name(part).replace(" ", "-") for part in str(key).split("_")
            )
            for key in keys.dropna().unique()
        }
        seen: dict[str, object] = {}
        for key, gid in lookup.items():
            if gid in seen:
                raise ValueError(
                    f"'{SOURCE}' EGE keys '{seen[gid]}' and '{key}' share the ID '{gid}'."
                )
            seen[gid] = key
        return keys.map(lookup)
