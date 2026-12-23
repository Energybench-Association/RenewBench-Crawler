"""AESO DATA PROCESSOR."""

from pathlib import Path

import pandas as pd
from loguru import logger

from rbc.config.schema import PublishConfig
from rbc.coordinates.mappings import OFFICIAL_LOCATOR, SYSOP_CODE_COL
from rbc.energy.aeso.locator import LOCATION_PROVIDER, AesoLocator
from rbc.energy.aeso.mappings import (
    FUELS_PER_EGE_TO_STAC,
    FUELS_TO_STAC,
    MPT_COL,
    OPERATOR_INFO,
)
from rbc.energy.utils.processing import ZARR_COLS, EnergyProcessor
from rbc.energy.utils.stac.entity import EntityTypeDefiner
from rbc.energy.utils.stac.fuel import FuelTypeDefiner
from rbc.publish.providers import ENERGYBENCH, Provider
from rbc.publish.stac import DatasetInfo
from rbc.utils.errors import DataStructureError

SOURCE = "aeso"
MST_OFFSET = pd.Timedelta(hours=7)  # Mountain Standard Time = UTC-7, all year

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
        "Copyright © Alberta Electric System Operator. All rights reserved. "
        "Officially for non-commercial, personal or educational use only "
        "(https://www.aeso.ca/legal/). Express written permission for reuse in EnergyBench "
        "obtained on 2026-11-30. Not endorsed by AESO.\n\n"
    ),
    license="proprietary",
    license_url="https://www.aeso.ca/legal/",
    providers=[
        Provider(
            name="Alberta Electric System Operator (AESO)",
            url="https://www.aeso.ca",
            roles=("producer", "licensor"),
        ),
        ENERGYBENCH,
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
        "- Locations: from AESO's map of existing generation units "
        f"({LOCATION_PROVIDER.url}), "
        "else from matching asset names to open plant databases (GEM, osm-powerplants, "
        "OpenStreetMap)."
    ),
    values="{Tres_verbose} generation (MW)",
    countries={"CA": "Canada"},
    continents=["North America"],
    keywords=["Canada", "Alberta", "AESO"],
)


class AesoProcessor(EnergyProcessor):
    """AESO data processor (s. `EnergyProcessor`).

    This processor implements the following abstract methods / hooks:
    - ✔ _get_own_coordinates: Own coordinates come from AESO's location data,
      coordinate finding used to locate the rest (retired assets).
    - ✘ _clean_file: Default sufficient.
    - ✔ _prepare_for_zarr: Data reformatting (timestamps).
    - ✔ _get_stac_fields: Metadata formatting.
    - ✘ _get_own_ids: Default sufficient.

    Attributes:
        df_official (pd.DataFrame): AESO's location data (s. `AesoLocator`), one row per
            asset (s. `AesoLocator._combine_by_asset`).
        fuel_def (FuelTypeDefiner): Definer for fuel-related energy STAC values.
        entity_def (EntityTypeDefiner): Definer for entity-related energy STAC values.
    """

    DATASET = AESO_DATASET
    TZ = "America/Edmonton"  # local clock ('Date (MPT)') used for file months & checks
    OPERATOR_INFO = OPERATOR_INFO
    LOCATION_PROVIDER = LOCATION_PROVIDER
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
        aeso_loc = AesoLocator(cache_dir=Path(self.resources_dir, "aeso_map"))
        self.df_official = aeso_loc.df

        # STAC fields for AESO (s. aeso/mappings.py)
        self.fuel_def = FuelTypeDefiner(FUELS_TO_STAC, FUELS_PER_EGE_TO_STAC)
        self.entity_def = EntityTypeDefiner(SOURCE, {})  # only to find groups

    # ------------------------------------------------------------------
    # HOOKS (s. EnergyProcessor)
    # ------------------------------------------------------------------
    def _get_own_coordinates(self, df_ege_run: pd.DataFrame) -> pd.DataFrame:
        """Add the coordinates from AESO's own location data to the distinct EGE rows.

        Coordinate finding includes the following steps (plus logging):
        - strip AESO's code prefix from the names ('AFG1 APF Athabasca' → 'APF Athabasca').
        - look up each EGE ID in AESO's location data (incl. operator and sites, for
            `_get_stac_fields`). An asset spread over several sites gets its units' mean
            point, which only tells the pipeline it is located, and a MultiPoint of its
            sites for STAC (s. `AesoLocator._combine_by_asset`). Assets the location
            data lacks (retired ones) are left to the pipeline.
        - define region column: every EGE = in Alberta except for one official point outside it
            - Fort Nelson (in BC but AESO's grid). Point is kept, region value left empty

        - NO sanity name check (unlike CEN): Names differ by nature (sysop often include
            equipment, the location data doesn't - e.g. '52MW Turbo Generator' vs 'Daishowa')
        - NO sanity region check (unlike CEN): region only just defined here.

        The rows are deliberately not deduped to one per EGE: the pipeline's own dedupe
        needs every variant (e.g. every fuel subtype an EGE reports). The location data's
        columns are constant per ID, so they survive that dedupe unchanged. EGEs without
        official coordinates keep empty ones, for the pipeline to fill.

        Args:
            df_ege_run (pd.DataFrame): The run's distinct EGE rows, coordinate finding's
                columns in raw names (s. `Run.df`).

        Returns:
            df_ege_run (pd.DataFrame): The EGE rows, names stripped, with the
                'official.*' columns added.
        """
        # 0. strip the code prefix from the names, for matching by the name only
        df_ege_run = df_ege_run.assign(
            **{
                self.name_col: self._strip_codes(
                    df_ege_run[self.name_col], df_ege_run[self.code_col]
                )
            }
        )

        # 1. look up all EGE IDs in AESO's location data (incl. operator, sites)
        df_ege_run = self._add_official_loc_columns(
            df_ege_run,
            cols=["lat", "lon", "geometry", "operator"],
        )
        located = df_ege_run[f"{OFFICIAL_LOCATOR}.lat"].notna()
        df_ege_run[f"{OFFICIAL_LOCATOR}.match_method"] = located.map(
            {True: f"{OFFICIAL_LOCATOR}_id_exact"}
        )

        # 2. overview of which EGEs were found (the location data has today's assets only)
        codes = df_ege_run[self.code_col]
        found = df_ege_run[f"{OFFICIAL_LOCATOR}.id"].notna()
        # by ID, as one may have several names (NPC1: 'Denis St. Pierre', 'Northstone ...')
        if not_found := sorted(codes[~found].unique()):
            logger.info(
                f"{len(not_found)} EGE IDs not in AESO location data: {not_found}"
            )
        several = df_ege_run[f"{OFFICIAL_LOCATOR}.geometry"].notna()
        if on_sites := sorted(df_ege_run.loc[several, self.name_col].unique()):
            logger.info(f"{len(on_sites)} EGEs lie on several sites: {on_sites}")

        # 3. add the region: Alberta for all except for one single official point outside it
        df_ege_run[f"{OFFICIAL_LOCATOR}.region"] = self.region
        off_region = pd.Index([])
        if self.region_reg is not None:
            levels = pd.Series(
                [
                    self.region_reg.classify_match(
                        self.country, self.region, (lat, lon)
                    )
                    for lat, lon in zip(
                        df_ege_run.loc[located, f"{OFFICIAL_LOCATOR}.lat"],
                        df_ege_run.loc[located, f"{OFFICIAL_LOCATOR}.lon"],
                    )
                ],
                index=df_ege_run.index[located],
                dtype=object,
            )
            off_region = levels.index[levels == "mismatch"]  # not "within_bounds"
            for code, name in (
                df_ege_run.loc[off_region, [self.code_col, self.name_col]]
                .drop_duplicates(subset=self.code_col)
                .itertuples(index=False)
            ):
                logger.info(
                    f"ID {code}: official point of '{name}' lies outside {self.region} - "
                    f"point kept, region left empty."
                )
            df_ege_run.loc[off_region, f"{OFFICIAL_LOCATOR}.region"] = None

        logger.info(
            f"Found coordinates for {codes[located].nunique()} of {codes.nunique()} EGE "
            f"IDs (on several sites: {codes[several].nunique()}, outside {self.region}: "
            f"{codes[off_region].nunique()}; left to the pipeline: "
            f"{codes[~located].nunique()})."
        )

        obsolete_cols = [f"{OFFICIAL_LOCATOR}.id"]
        return df_ege_run.drop(columns=obsolete_cols)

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
        """Give each EGE variant's AESO-specific STAC fields (the rest: s. `EnergyProcessor`).

        - "entity_name": orig. "Asset Name" without its code ("Asset Short Name") prefix
        - "operator": pool participant from the location data (s. `AesoLocator`)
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
        Name, fuels and capacity are each variant's at its file's start, operator and
        sites are today's in the location data (the same for all variants). AESO provides
        no status.

        Args:
            df_ege_locators (pd.DataFrame): The EGEs as coordinate finding returned them,
                once per "id".
            df_ege_sysop (pd.DataFrame): The EGE information from raw generation data.
            active_periods (pd.Series): The months each EGE reports values in, by its ID.
            totals (pd.Series): Each EGE's total generation, by its ID.

        Returns:
            pd.DataFrame: The fields above, indexed by "id" and "since".
        """
        # Trim dataframe down to one row per EGE variant (its file's first)
        df_ege_variants = df_ege_sysop.drop_duplicates(subset=["id", "since"])
        df_ege_variants = df_ege_variants.set_index(["id", "since"])
        ids = df_ege_variants.index.get_level_values("id")
        codes = df_ege_locators.set_index("id")[SYSOP_CODE_COL]
        df_stac_fields = pd.DataFrame(index=df_ege_variants.index)

        # --- ADD ENERGY FIELD(S): entity_name, fuel_type, fuel_subtype, hybrid_fuel_types
        df_stac_fields["entity_name"] = self._strip_codes(
            df_ege_variants[self.name_col], codes.reindex(ids)
        )
        df_stac_fields = df_stac_fields.join(
            self.fuel_def.map(df=df_ege_variants.reset_index(), by=("id", "since"))
        )

        # --- ADD ENERGY FIELD(S): generation_capacity, storage_power
        is_storage = df_stac_fields["fuel_type"] == "storage"
        capacity = pd.to_numeric(
            df_ege_variants["generation_capacity"], errors="coerce"
        )
        df_stac_fields["generation_capacity"] = capacity.where(~is_storage)
        df_stac_fields["storage_power"] = capacity.where(is_storage)

        # --- ADD ENERGY FIELD(S): operator, entity_type="portfolio", geometry (official)
        # from the 'official.*' columns of `_get_own_coordinates` (a sibling's = its donor's)
        locations = df_ege_locators.set_index("id")
        locations = locations.where(locations["sibling_of"].isna())
        several = locations[f"{OFFICIAL_LOCATOR}.geometry"].notna()  # by EGE ID
        df_stac_fields["operator"] = (
            locations[f"{OFFICIAL_LOCATOR}.operator"].reindex(ids).to_numpy()
        )
        df_stac_fields["geometry"] = (
            locations[f"{OFFICIAL_LOCATOR}.geometry"].reindex(ids).to_numpy()
        )
        df_stac_fields["entity_type"] = (
            df_stac_fields["geometry"].notna().map({True: "portfolio"})
        )

        # --- ADD ENERGY FIELD(S): entity_type="group", facility_name (parts of one)
        # by each EGE's latest name
        names = df_stac_fields["entity_name"].groupby(level="id").last()
        candidates = locations[["lat", "lon"]].assign(entity_name=names, code=None)
        groups = self.entity_def.find_groups(
            df_ege=candidates[~several].reset_index(),
            active_periods=active_periods,
            totals=totals,
        )
        id_of = pd.Series(ids, index=df_stac_fields.index)
        df_stac_fields["entity_type"] = id_of.map(groups["entity_type"]).fillna(
            df_stac_fields["entity_type"]
        )
        df_stac_fields["facility_name"] = id_of.map(groups["facility_name"])
        if len(groups):
            logger.info(
                f"{len(groups)} EGEs are parts of {groups['facility_name'].nunique()} "
                f"facilities: {sorted(groups['facility_name'].unique())}"
            )
        return df_stac_fields

    # ------------------------------------------------------------------
    # SECONDARY HELPERS
    # ------------------------------------------------------------------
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
