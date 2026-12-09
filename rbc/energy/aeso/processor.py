"""AESO DATA PROCESSOR."""

from pathlib import Path

import pandas as pd
from loguru import logger

from rbc.config.schema import PublishConfig
from rbc.coordinates.mappings import OFFICIAL_LOCATOR, OPERATOR_METADATA, SYSOP_CODE_COL
from rbc.energy.aeso.mappings import FUELS_PER_EGE_TO_STAC, FUELS_TO_STAC
from rbc.energy.aeso.registry import AesoCoordinateRegistry
from rbc.energy.utils.processing import ZARR_COLS, EnergyProcessor
from rbc.energy.utils.stac.entity import EntityTypeDefiner
from rbc.energy.utils.stac.fuel import FuelTypeDefiner
from rbc.publish.stac import DatasetInfo
from rbc.utils.errors import DataStructureError

SOURCE = "aeso"

# AESO columns
META = OPERATOR_METADATA[SOURCE]
COUNTRY = META["country"]
REGION = "Alberta"  # AESO's grid (but for Fort Nelson, BC, s. `_get_own_coordinates`)
NAME_COL = META["name_col"]  # e.g. 'AFG1 APF Athabasca' (the code, then the name)
CODE_COL = META["code_col"]  # e.g. 'AFG1'
MPT_COL = "Date (MPT)"  # Mountain Prevailing Time: the local clock, incl. DST
MST_OFFSET = pd.Timedelta(hours=7)  # Mountain Standard Time = UTC-7, all year

# Map: AESO's raw columns → the shared layout's (s. docs/data_sources.md, renamed on loading)
AESO_COLUMNS = {
    "Date (MST)": "timestamp",
    "Volume": "value",
    "Maximum Capability": "generation_capacity",
    "Fuel Type": "fuel_type",
    "Sub Fuel Type": "fuel_subtype",
}

# STAC Collection details for AESO, its license and our processing
AESO_DATA_URL = "https://www.aeso.ca/market/market-and-system-reporting/data-requests/historical-generation-data/"
AESO_DATASET = DatasetInfo(
    sysop=SOURCE,
    sysop_long="Alberta Electric System Operator (AESO)",
    title="AESO (Canada, Alberta) {tres_verbose} generation per asset",
    description=(
        "{Tres_verbose} generation in MW (the interval's average) of each generating "
        "asset of the Alberta Interconnected Electric System (AIES), as published by the "
        "Alberta Electric System Operator (AESO) in its historical Current Supply and "
        "Demand (CSD) data. It is what was generated at the unit, not the settlement "
        "meter data, i.e. not necessarily what was delivered to the grid.\n\n"
        "Officially for non-commercial, personal or educational use only "
        "(https://www.aeso.ca/legal/). Express written permission for reuse in EnergyBench "
        "obtained on 2026-11-30. Not endorsed by AESO.\n\n"
    ),
    license="proprietary",
    license_url="https://www.aeso.ca/legal/",
    providers=[
        {
            "name": "Alberta Electric System Operator (AESO)",
            "roles": ["producer", "licensor"],
            "url": "https://www.aeso.ca",
        },
        {
            "name": "EnergyBench Association",
            "roles": ["processor", "host"],
            "url": "https://www.energybench.org",
        },
    ],
    citation=(
        "Alberta Electric System Operator (AESO), Canada: historical generation data "
        f"(CSD), {AESO_DATA_URL}. Processed and published by the EnergyBench "
        "Association, https://www.energybench.org."
    ),
    lineage=(
        "Processing into Icechunk repositories:\n"
        "- Values: AESO's values ('Volume', the interval's average in MW) are kept as "
        "reported, a storage asset's charging as negative.\n"
        "- Times: converted from Mountain Standard Time ('Date (MST)', UTC-7 all year) "
        "to UTC.\n\n"
        "Processing into STAC metadata:\n"
        "- Mappings: fuel types and IDs are mapped to the STAC energy extension's "
        "fields, the operator is the asset's pool participant.\n"
        "- Locations: from AESO's map of existing generation units, else from matching "
        "asset names to open plant databases (GEM, osm-powerplants, OpenStreetMap)."
    ),
    values="{Tres_verbose} generation (MW)",
    countries={"CA": "Canada"},
    continents=["North America"],
    keywords=["Canada", "Alberta", "AESO"],
)


class AesoProcessor(EnergyProcessor):
    """AESO data processor (s. `EnergyProcessor`).

    This processor implements the following abstract methods / hooks:
    - ✔ _get_own_coordinates: Own coordinates come from AESO's generation unit map registry,
      coordinate finding used to locate the rest (retired assets).
    - ✘ _clean_file: Default sufficient.
    - ✔ _prepare_for_zarr: Data reformatting (timestamps).
    - ✔ _get_stac_fields: Metadata formatting.
    - ✘ _get_own_ids: Default sufficient.

    Attributes:
        df_registry (pd.DataFrame): AESO's assets, one row each (s.
            `AesoCoordinateRegistry._combine_by_asset`).
        fuel_def (FuelTypeDefiner): Definer for fuel-related energy STAC values.
        entity_def (EntityTypeDefiner): Definer for entity-related energy STAC values.
    """

    DATASET = AESO_DATASET
    TZ = "America/Edmonton"  # local clock ('Date (MPT)') used for file months & checks
    COLUMNS = AESO_COLUMNS
    EGE_COLUMNS = [NAME_COL, "generation_capacity", "fuel_type", "fuel_subtype"]
    STAC_DEFAULTS = {  # s. docs/data_sources.md
        "entity_type": "facility",
        "measurement_type": "gross_output",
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
        """Initialize the AESO raw data processor.

        Args:
            input_dir (Path): The directory containing subfolders of AESO raw data.
            resources_dir (Path): The directory containing resources for coordinate finding.
            output_dir (Path): The output directory for processed energy generation data.
            release (str): The release to write and publish, e.g. "v0.1.0".
            publish_cfg (PublishConfig): Where to publish.
            publish (bool, optional): Whether to publish the repository and the STAC
                records (s. `publish_cfg`). If False, the repository is written into
                `output_dir` and the STAC records only as JSON. Defaults to True.
            periods (list[str] | None, optional): Years or months of raw data to
                process, e.g. ["2015", "2020-03"]. Defaults to None, i.e. all raw files.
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
        registry = AesoCoordinateRegistry(
            cache_dir=Path(self.resources_dir, "aeso_registry")
        )
        self.df_registry = registry.df_registry

        # STAC fields for AESO (s. aeso/mappings.py)
        self.fuel_def = FuelTypeDefiner(FUELS_TO_STAC, FUELS_PER_EGE_TO_STAC)
        self.entity_def = EntityTypeDefiner(SOURCE, {})  # only to find groups

    # ------------------------------------------------------------------
    # HOOKS (s. EnergyProcessor)
    # ------------------------------------------------------------------
    def _get_own_coordinates(self, df_ege_sysop: pd.DataFrame) -> pd.DataFrame:
        """Add the coordinates of AESO's own EGE registry to the distinct EGE rows.

        Coordinate finding includes the following steps (plus logging):
        - strip AESO's code prefix from the names ('AFG1 APF Athabasca' → 'APF Athabasca').
        - look up each EGE ID in the AESO EGE registry (incl. operator and sites, for
            `_get_stac_fields`). An asset spread over several sites gets its units' mean
            point, which only tells the pipeline it is located, and a MultiPoint of its
            sites for STAC (s. `AesoCoordinateRegistry._combine_by_asset`). Assets the
            registry doesn't list (retired ones) are left to the pipeline.
        - define region column: every EGE = in Alberta except for one registry EGE outside it
            - Fort Nelson (in BC but AESO's grid). Point is kept, region value left empty

        - NO sanity name check (unlike CEN): Names differ by nature (sysop often include
            equipment, registry the EGE - e.g. '52MW Turbo Generator' vs 'Daishowa')
        - NO sanity region check (unlike CEN): region only just defined here.

        The rows are deliberately not deduped to one per EGE: the pipeline's own dedupe
        needs every variant (e.g. every fuel subtype an EGE reports). The registry columns
        are constant per ID, so they survive that dedupe unchanged. EGEs without registry
        coordinates keep empty ones, for the pipeline to fill.

        Args:
            df_ege_sysop (pd.DataFrame): The distinct EGE rows of a run (s. `Run.df`).

        Returns:
            df_ege_locators (pd.DataFrame): The EGE rows, names stripped, with the
                'official.*' columns added.
        """
        # 0. strip the code prefix from the names, for matching by the name only
        df_ege_locators = df_ege_sysop.assign(
            **{
                NAME_COL: self._strip_codes(
                    df_ege_sysop[NAME_COL], df_ege_sysop[CODE_COL]
                )
            }
        )

        # 1. look up all EGE IDs in the official AESO registry (incl. operator, sites)
        df_ege_locators = self._add_registry_columns(
            df_ege_locators,
            code_col=CODE_COL,
            cols=["lat", "lon", "geometry", "operator"],
        )
        located = df_ege_locators[f"{OFFICIAL_LOCATOR}.lat"].notna()
        df_ege_locators[f"{OFFICIAL_LOCATOR}.match_method"] = located.map(
            {True: f"{OFFICIAL_LOCATOR}_id_exact"}
        )

        # 2. overview of which EGEs were found (the registry lists today's assets only)
        codes = df_ege_locators[CODE_COL]
        found = df_ege_locators[f"{OFFICIAL_LOCATOR}.id"].notna()
        # by ID, as one may have several names (NPC1: 'Denis St. Pierre', 'Northstone ...')
        if not_found := sorted(codes[~found].unique()):
            logger.info(f"{len(not_found)} EGE IDs not in AESO registry: {not_found}")
        several = df_ege_locators[f"{OFFICIAL_LOCATOR}.geometry"].notna()
        if on_sites := sorted(df_ege_locators.loc[several, NAME_COL].unique()):
            logger.info(f"{len(on_sites)} EGEs lie on several sites: {on_sites}")

        # 3. add the region: Alberta for all except for one single registry point outside it
        df_ege_locators[f"{OFFICIAL_LOCATOR}.region"] = REGION
        off_region = pd.Index([])
        region_reg = self.shared.region_reg if self.shared else None
        if region_reg is not None:
            levels = pd.Series(
                [
                    region_reg.classify_match(COUNTRY, REGION, (lat, lon))
                    for lat, lon in zip(
                        df_ege_locators.loc[located, f"{OFFICIAL_LOCATOR}.lat"],
                        df_ege_locators.loc[located, f"{OFFICIAL_LOCATOR}.lon"],
                    )
                ],
                index=df_ege_locators.index[located],
                dtype=object,
            )
            off_region = levels.index[levels == "mismatch"]  # not "within_bounds"
            for code, name in (
                df_ege_locators.loc[off_region, [CODE_COL, NAME_COL]]
                .drop_duplicates(subset=CODE_COL)
                .itertuples(index=False)
            ):
                logger.info(
                    f"ID {code}: registry point of '{name}' lies outside {REGION} - "
                    f"point kept, region left empty."
                )
            df_ege_locators.loc[off_region, f"{OFFICIAL_LOCATOR}.region"] = None

        logger.info(
            f"Found coordinates for {codes[located].nunique()} of {codes.nunique()} EGE "
            f"IDs (on several sites: {codes[several].nunique()}, outside {REGION}: "
            f"{codes[off_region].nunique()}; left to the pipeline: "
            f"{codes[~located].nunique()})."
        )

        obsolete_cols = [f"{OFFICIAL_LOCATOR}.id"]
        return df_ege_locators.drop(columns=obsolete_cols)

    def _prepare_for_zarr(
        self, df_eg: pd.DataFrame, month: str
    ) -> tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
        """Bring one raw CSV (one local month) into the shared layout for the repository.

        Return a df with columns ZARR_COLS ("id", "timestamp", and "value"):
        - "id": get from global helper
        - "timestamp": 'Date (MST)' in UTC (MST is UTC-7 all year, so no DST gaps or
          repeats), checked against the local clock 'Date (MPT)'
        - "value": 'Volume' (the interval's average in MW), as reported

        AESO reports one row per asset and interval, so no values are combined.

        Args:
            df_eg (pd.DataFrame): A raw CSV's rows, with their EGE's global 'id'.
            month (str): The local month the CSV holds, e.g. '2020-06'.

        Returns:
            tuple[pd.DataFrame, dict[str, pd.DataFrame]]: The generation data in the
                ZARR_COLS layout (UTC tz-aware), and no rows kept out.

        Raises:
            DataStructureError: If 'Date (MST)' and 'Date (MPT)' column values disagree,
                or a time lies outside the month.
        """
        utc = (pd.to_datetime(df_eg["timestamp"]) + MST_OFFSET).dt.tz_localize("UTC")
        local = utc.dt.tz_convert(self.TZ).dt.tz_localize(None)

        if (local != pd.to_datetime(df_eg[MPT_COL])).any():
            raise DataStructureError("'Date (MST)' and 'Date (MPT)' disagree.")
        if (local.dt.strftime("%Y-%m") != month).any():
            raise DataStructureError("'Date (MPT)' outside the month.")

        df_zarr = df_eg.assign(timestamp=utc).reindex(columns=ZARR_COLS)
        return df_zarr, {}

    def _get_stac_fields(
        self,
        df_ege_locators: pd.DataFrame,
        df_ege_sysop: pd.DataFrame,
        active_periods: pd.Series,
        totals: pd.Series,
    ) -> pd.DataFrame:
        """Give each EGE's AESO-specific STAC fields (the rest: s. `EnergyProcessor`).

        - "entity_name": orig. "Asset Name" without its code ("Asset Short Name") prefix
        - "operator": pool participant from the AESO registry
        - "fuel_type"(s): orig. "Fuel Type" and "Sub Fuel Type" mapped to STAC's vocabulary
            (s. FUELS_TO_STAC)
        - "generation_capacity": "Maximum Capability"
        - "storage_power": the same, instead, for storage
        - "entity_type":
            "portfolio" for an asset on several sites (s. `_get_own_coordinates`), its
            geometry these sites (a MultiPoint),
            "group" for one of several assets of a facility (s. `find_groups`, by name
            and location),
            "facility" in all other cases (s. STAC_DEFAULTS)
        - "facility_name": based on orig. "Asset Name"
        - "measurement_type": default (s. STAC_DEFAULTS)
        Name, fuels and capacity are the latest the generation data reports, operator
        and sites today's registry. AESO provides no status.

        Args:
            df_ege_locators (pd.DataFrame): The EGEs as coordinate finding returned them,
                once per "id".
            df_ege_sysop (pd.DataFrame): The EGE information from raw generation data.
            active_periods (pd.Series): The months each EGE reports values in, by its ID.
            totals (pd.Series): Each EGE's total generation, by its ID.

        Returns:
            pd.DataFrame: The fields above, indexed by EGE ID.
        """
        # Trim dataframe down to the one row per EGE, keeping the newest
        latest = df_ege_sysop.drop_duplicates(subset="id", keep="last")
        codes = df_ege_locators.set_index("id")[SYSOP_CODE_COL]
        fields = pd.DataFrame(index=pd.Index(df_ege_locators["id"], name="id"))

        # --- ADD ENERGY FIELD(S): entity_name
        latest_by_id = latest.set_index("id").reindex(fields.index)  # if empty=no value
        fields["entity_name"] = self._strip_codes(latest_by_id[NAME_COL], codes).fillna(
            df_ege_locators.set_index("id")["entity_name"]  # EGEs without values
        )
        fields = fields.join(self.fuel_def.map(df=latest))

        # --- ADD ENERGY FIELD(S): generation_capacity, storage_power
        is_storage = fields["fuel_type"] == "storage"
        capacity = pd.to_numeric(latest_by_id["generation_capacity"], errors="coerce")
        fields["generation_capacity"] = capacity.where(~is_storage)
        fields["storage_power"] = capacity.where(is_storage)

        # --- ADD ENERGY FIELD(S): operator, entity_type="portfolio", geometry (registry)
        # from the registry columns of `_get_own_coordinates` (a sibling's are its donor's)
        registry = df_ege_locators.set_index("id")
        registry = registry.where(registry["sibling_of"].isna())
        fields["operator"] = registry[f"{OFFICIAL_LOCATOR}.operator"]
        fields["geometry"] = registry[f"{OFFICIAL_LOCATOR}.geometry"]  # several sites
        several = fields["geometry"].notna()
        fields["entity_type"] = pd.Series("portfolio", index=fields.index).where(
            several
        )

        # --- ADD ENERGY FIELD(S): entity_type="group", facility_name (parts of one)
        candidates = df_ege_locators.set_index("id")[["lat", "lon"]].assign(
            entity_name=fields["entity_name"], code=None
        )
        groups = self.entity_def.find_groups(
            df_ege=candidates[~several].reset_index(),
            active_periods=active_periods,
            totals=totals,
        )
        ids = fields.index.to_series()
        fields["entity_type"] = ids.map(groups["entity_type"]).fillna(
            fields["entity_type"]
        )
        fields["facility_name"] = ids.map(groups["facility_name"])
        if len(groups):
            logger.info(
                f"{len(groups)} EGEs are parts of {groups['facility_name'].nunique()} "
                f"facilities: {sorted(groups['facility_name'].unique())}"
            )
        return fields

    # ------------------------------------------------------------------
    # SECONDARY HELPERS
    # ------------------------------------------------------------------
    def _add_registry_columns(
        self, df: pd.DataFrame, code_col: str, cols: list[str]
    ) -> pd.DataFrame:
        """Join the official AESO registry columns to the rows by EGE ID, as 'official.<col>'.

        Args:
            df (pd.DataFrame): Rows of EGEs, with their AESO ID in `code_col`.
            code_col (str): Name of the column holding the AESO ID (e.g. 'AFG1').
            cols (list[str]): Registry columns to join (s.
                `AesoCoordinateRegistry._combine_by_asset`).

        Returns:
            pd.DataFrame: The rows with "official.id" and the 'official.<col>' columns added.
        """
        key = df[code_col].astype("string").str.strip()  # 'AFG1 ' = 'AFG1'
        registry = self.df_registry[["id", *cols]].rename(
            columns=lambda c: f"{OFFICIAL_LOCATOR}.{c}"
        )
        # left join, so EGEs not in the registry keep empty values.
        return (
            df.assign(_key=key)  # the code column itself is left as is
            .merge(
                registry, left_on="_key", right_on=f"{OFFICIAL_LOCATOR}.id", how="left"
            )
            .drop(columns="_key")
        )

    @staticmethod
    def _strip_codes(names: pd.Series, codes: pd.Series) -> pd.Series:
        """Remove AESO's code from the start of its names ('AFG1 APF Athabasca').

        Args:
            names (pd.Series): The 'Asset Name' values.
            codes (pd.Series): The 'Asset Short Name' values, in the same index.

        Returns:
            pd.Series: The names without a leading code (others as they are).
        """
        return pd.Series(
            [
                name[len(code) :].strip()
                if isinstance(name, str)
                and isinstance(code, str)
                and name.startswith(f"{code} ")
                else name
                for name, code in zip(names, codes)
            ],
            index=names.index,
            dtype=object,
        )
