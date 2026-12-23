"""PROCESSING.

The energy processors' shared base (s. `EnergyProcessor`) and output layout.

Every processor writes its operator's data in the same columns, so that the Zarr and STAC
steps can treat all operators alike:
- Zarr data: one row per energy generating entity (EGE) and timestamp = time series EG data,
- STAC data: one row per variant of an EGE (one STAC Item each, s. STAC_SPLIT_COLS), its
  columns named after the STAC energy extension.

Both identify an EGE by its global ID ('id', s. `EnergyProcessor._get_global_ids`), the
ID of its first STAC Item. A column an operator doesn't provide stays empty, i.e. its value
is unknown.
"""

from abc import ABC, abstractmethod
from dataclasses import replace
from pathlib import Path
from typing import ClassVar

import numpy as np
import pandas as pd
from loguru import logger
from shapely.geometry.base import BaseGeometry

from rbc.config.schema import PublishConfig
from rbc.coordinates.map import build_map
from rbc.coordinates.mappings import (
    OFFICIAL_LOCATOR,
    SYSOP_CODE_COL,
    SYSOP_NAME_COL,
    SYSOP_REGION_COL,
)
from rbc.coordinates.orchestrator import find_coordinates
from rbc.coordinates.pipelines import SharedResources, build_shared_resources
from rbc.coordinates.resources.natural_earth import RegionRegistry
from rbc.coordinates.utils.values import normalize_name
from rbc.energy.utils.load import Run, load_runs
from rbc.energy.utils.mappings import LAYOUT_COLUMNS, OperatorInfo
from rbc.energy.utils.stac.entity import EntityTypeDefiner, entity_ids
from rbc.energy.utils.stac.geometry import geometries
from rbc.energy.utils.stac.measurement import MeasurementTypeDefiner
from rbc.energy.utils.stac.status import StatusDefiner
from rbc.energy.utils.temporal import get_period_bounds
from rbc.publish.icechunk_store import (
    EnergyIcechunkWriter,
    get_storage_location,
    open_or_create_repository,
)
from rbc.publish.providers import (
    GEM,
    NATURAL_EARTH,
    OSM,
    OSMPP,
    PPM,
    Link,
    Provider,
)
from rbc.publish.stac import (
    DatasetInfo,
    EnergyStacBuilder,
    drop_stac,
    publish_stac,
    validate,
    write_stac,
)
from rbc.utils.errors import DataStructureError, MissingDataError
from rbc.utils.io import load_df_from_file, write_df_to_csv
from rbc.utils.temporal import get_resolution

# Columns of the Zarr data: one row per EGE and timestamp
ZARR_COLS = ["id", "timestamp", "value"]

# Columns of the STAC data: one row per EGE variant (all from the energy extension, but
# 'id', 'since', 'geometry', 'providers' and 'links')
STAC_COLS = [
    "id",
    "since",  # when the variant starts (in UTC)
    "entity_ids",
    "entity_name",
    "entity_type",
    "facility_name",
    "group_name",
    "operator",
    "fuel_type",
    "fuel_subtype",
    "hybrid_fuel_types",
    "generation_capacity",
    "storage_power",
    "status",
    "measurement_type",
    "lat",
    "lon",
    "region",
    "geometry",
    "providers",  # besides the dataset's own (s. `_get_providers`)
    "links",  # map of use → its source pages (s. `_get_links`)
]

# Map: STAC field an operator may give a default → the values it may take
DEFAULTABLE_FIELDS = {
    d.FIELD: d.VALUES
    for d in (EntityTypeDefiner, MeasurementTypeDefiner, StatusDefiner)
}

# List: STAC fields whose value changes create a new variant of an EGE = a new STAC Item.
# Excluded:
# - "operator"/"generation_capacity": change back and forth (e.g. AESO's temporary derates)
# - "id"/"lat"/"lon"/"region": one value per EGE (new ID = new EGE, location only found once)
STAC_SPLIT_COLS = [
    "entity_name",
    "fuel_type",
    "fuel_subtype",
    "hybrid_fuel_types",
    "status",
]


# ------------------------------------------------------------------
# BASE PROCESSOR
# ------------------------------------------------------------------
class EnergyProcessor(ABC):
    """Abstract base class of energy processor classes.

    This class coordinates the raw energy data transformation into an Icechunk release and
    STAC metadata Collection and Items.
    Subclasses must all set the class attributes and overwrite the abstract methods
    `_prepare_for_zarr` and `_get_stac_fields`. Other hooks are optional.

    Attributes:
        DATASET (DatasetInfo): What the operator's Collections say about the dataset.
        TZ (str): The IANA time zone the raw files' periods are local to.
        OPERATOR_INFO (OperatorInfo): The operator's raw data columns and details, shared
            with coordinate finding (s. `<sysop>/mappings.py`). Requires "time_col" and
            "value_col".
        EXTRA_EGE_COLUMNS (list[str], Optional): The operator's own raw columns with one
            value per EGE (not per timestamp) that `_get_stac_fields` reads, besides the
            ones every operator keeps (s. `ege_sysop_columns`), e.g. ONS's "ceg".
        STAC_DEFAULTS (dict[str, str], Optional): Map of STAC field → its default value,
            e.g. {"status": "active"}. Used when field not defined by `_get_stac_fields`.
        LOCATION_PROVIDER (Provider | None, Optional): The provider of the operator's own
            location data, credited where it locates an EGE. Defaults to None, e.g. where the
            raw data itself has the locations.
        input_dir (Path): The directory containing subfolders of raw csv files.
        resources_dir (Path): The directory containing resources for coordinate finding.
        output_dir (Path): The output directory for processed energy generation data.
        coordinates_dir (Path): The output directory for coordinate finding results.
        release (str): The release to write and publish, e.g. "v0.1.0".
        publish_cfg (PublishConfig): Where the data is published.
        publish (bool): Whether to publish the release, or only write it locally.
        periods (list[str] | None): Years or months of raw data to process (None: all).
        country (str): The operator's country (s. OPERATOR_INFO).
        region (str | None): The operator's region, None if it covers its whole country.
        name_col (str): The raw column of the EGEs' names.
        code_col (str | None): The raw column of the EGEs' codes, None without one.
        column_mapping (dict[str, str]): Map of the operator's raw columns → the shared
            layout's (s. LAYOUT_COLUMNS), renamed on loading (e.g. "Volume" → "value").
        ege_sysop_columns (list[str]): Each EGE's columns kept from the raw files for STAC:
            `name_col`, EXTRA_EGE_COLUMNS and the layout's besides ZARR_COLS.
        shared (SharedResources | None): Coordinate finding's resources, None without it.
        region_reg (RegionRegistry | None): Natural Earth region lookup (from `shared`),
            None without coordinate finding.
        df_official (pd.DataFrame | None): The operator's own location data, one row per ID
            in "id" (s. `_add_official_loc_columns`), set by the child; None without any.
    """

    DATASET: ClassVar[DatasetInfo]
    TZ: ClassVar[str]
    OPERATOR_INFO: ClassVar[OperatorInfo]
    EXTRA_EGE_COLUMNS: ClassVar[list[str]] = []
    STAC_DEFAULTS: ClassVar[dict[str, str]] = {}
    LOCATION_PROVIDER: ClassVar[Provider | None] = None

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
        """Initialize the processor.

        Args:
            input_dir (Path): The directory containing subfolders of raw data.
            resources_dir (Path): The directory containing resources for coordinate finding.
            output_dir (Path): The output directory for processed energy generation data.
            release (str): The release to write and publish, e.g. "v0.1.0".
            publish_cfg (PublishConfig): Where to publish.
            publish (bool, optional): Whether to publish the repository and the STAC
                records (s. `publish_cfg`). If False, the repository is written into
                `output_dir` and the STAC records only as JSON. Defaults to True.
            periods (list[str] | None, optional): Years or months of raw data to
                process, e.g. ["2024", "2025-03"]. Defaults to None, i.e. all raw files.

        Raises:
            TypeError: If the subclass doesn't set all class attributes, or OPERATOR_INFO
                lacks "time_col" or "value_col".
            ValueError: If a STAC default is for a field without a vocabulary, or a value
                the field doesn't allow (s. DEFAULTABLE_FIELDS).
            ValueError: If publishing while a URL is still the config's placeholder (s.
                `PublishConfig.check_publishable`).
        """
        required = ("DATASET", "TZ", "OPERATOR_INFO")
        if missing := [a for a in required if not hasattr(self, a)]:
            raise TypeError(f"{type(self).__name__} doesn't set {missing}.")
        if missing := [
            r for r in ("time_col", "value_col") if r not in self.OPERATOR_INFO
        ]:
            raise TypeError(f"{type(self).__name__}'s OPERATOR_INFO lacks {missing}.")

        for field, value in self.STAC_DEFAULTS.items():
            if value not in DEFAULTABLE_FIELDS.get(field, ()):
                raise ValueError(f"Incorrect STAC default: {field}={value!r}.")

        self.input_dir = input_dir
        self.resources_dir = resources_dir
        self.output_dir = output_dir
        self.coordinates_dir = Path(output_dir, "coordinates")
        self.release = release
        self.publish_cfg = publish_cfg
        self.publish = publish
        self.periods = periods
        if publish:
            publish_cfg.check_publishable()

        # Sysop-specific metadata required for performing processing
        self.country = self.OPERATOR_INFO["country"]
        self.region = self.OPERATOR_INFO.get("region")
        self.name_col = self.OPERATOR_INFO["name_col"]
        self.code_col = self.OPERATOR_INFO.get("code_col")
        self.run_coordinate_finding_pipeline = self.OPERATOR_INFO["name_matchable"]

        self.column_mapping = {
            self.OPERATOR_INFO[role]: col
            for role, col in LAYOUT_COLUMNS.items()
            if role in self.OPERATOR_INFO
        }
        self.ege_sysop_columns = [
            self.name_col,
            *self.EXTRA_EGE_COLUMNS,
            *(col for col in self.column_mapping.values() if col not in ZARR_COLS),
        ]

        # Resources for coordinate finding - prep for pipeline and use of official sysop data
        self.shared: SharedResources | None = None
        if self.run_coordinate_finding_pipeline:
            self.shared = build_shared_resources(
                sysop=self.DATASET.sysop, resources_dir=self.resources_dir
            )

        self.df_official: pd.DataFrame | None = None

        # Resources for STAC geometry definition
        self.region_reg: RegionRegistry | None = (
            self.shared.region_reg if self.shared else None
        )

    # ------------------------------------------------------------------
    # ENTRYPOINT
    # ------------------------------------------------------------------
    def process_data(self) -> None:
        """Process previously downloaded, raw energy generation data, run by run.

        Raises:
            MissingDataError: If there is no raw data (for the identified periods).
        """
        runs = list(
            load_runs([self.input_dir], sysop=self.DATASET.sysop, periods=self.periods)
        )
        if not runs:
            for_periods = f" for {self.periods}" if self.periods else ""
            raise MissingDataError(
                f"No raw '{self.DATASET.sysop}' data found in {self.input_dir}{for_periods}."
            )

        dfs_ege_locators = []  # each run's EGEs with their coordinates, for the map
        for run in runs:
            logger.info(f"Processing run '{run.name}'")
            try:
                dfs_ege_locators.append(self._process_run(run))
            except Exception as e:
                logger.exception(f"Processing {run.map_label} failed: {e}")
                raise

        build_map(
            dfs_ege_locators,
            labels=[run.map_label for run in runs],
            output_dir=self.coordinates_dir,
        )

    def _process_run(self, run: Run) -> pd.DataFrame:
        """Process one run (raw data dir) end to end (s. class docstring).

        Each run (raw data dir such as one temporal resolution) is processed end to end:
        1. Coordinates:
           a) use sysop's own coords/data (`_get_own_coordinates`), then
           b) coordinate finding pipeline for rest (if the operator is `name_matchable`).
        2. Generation data: one raw file at a time
           a) load, rename to the shared layout (`column_mapping`), clean (`_clean_file`),
           b) bring into Zarr layout (`_prepare_for_zarr`), check (`_check_zarr_rows`),
           c) write to the release's Icechunk repository.
        3. STAC:
           a) build one Item per EGE variant (via `_get_stac_fields`, s. STAC_SPLIT_COLS)
           b) build one Collection per run,
           c) validate, write and publish.
        Rows kept out of the data are written to `<output_dir>/review/` for review.
        Any inconsistency raises and stops processing, rather than being skipped.

        Args:
            run (Run): The run's EGE rows and raw files.

        Returns:
            pd.DataFrame: The run's EGEs with their coordinates (one row per EGE).

        Raises:
            NotImplementedError: If the operator doesn't use coordinate finding.
            ValueError: If coordinate finding returns no EGEs for the run.
        """
        # Step 1: find coordinates and store info in a dataframe (one row per EGE)
        df_ege_run = self._get_own_coordinates(run.df)  # HOOK!
        if not self.run_coordinate_finding_pipeline:
            # todo: logic for sysops without any kind of coordinate finding (e.g. AEMO)
            raise NotImplementedError(f"{type(self).__name__} no coordinate finding.")

        df_ege_locators = find_coordinates(
            replace(run, df=df_ege_run),
            shared=self.shared,
            output_dir=self.coordinates_dir,
        )

        if df_ege_locators is None or len(df_ege_locators) == 0:
            raise ValueError(f"Coordinate finding returned no EGEs for {run.name}.")

        df_ege_locators = df_ege_locators.assign(
            id=self._get_global_ids(
                codes=df_ege_locators[SYSOP_CODE_COL],
                names=df_ege_locators[SYSOP_NAME_COL],
            )
        )

        # Step 2: get raw EG data and build Icechunk repo for release
        step, tres_iso = get_resolution(run.name)  # the raw data dir's, e.g. "1h"
        storage = get_storage_location(
            f"energy/{self.DATASET.sysop}/{tres_iso}/repository",
            self.publish_cfg,
            publish=self.publish,
            local_dir=Path(self.output_dir, "icechunk"),
        )
        entities = sorted(df_ege_locators["id"].dropna().unique())
        file_periods = [path.stem for path in run.files]  # a year, month or day each

        ic_writer = EnergyIcechunkWriter(
            repo=open_or_create_repository(storage, self.publish_cfg),
            tag=self.release,
            entities=entities,
            start=get_period_bounds(file_periods[0], self.TZ)[0],
            end=get_period_bounds(file_periods[-1], self.TZ)[1],
            step=step,
            chunks=(
                self.publish_cfg.chunks.entities,
                int(pd.Timedelta(days=self.publish_cfg.chunks.days) / step),
            ),
        )

        # Dataframe for the EGEs' own rows, stored again each time they change ("since")
        df_ege_sysop = pd.DataFrame()
        last_signatures = pd.Series(dtype=object)  # each EGE's latest rows (hashed)
        totals = pd.Series(dtype=float)  # each EGE's total generation
        active_periods: dict[str, set[str]] = {}  # time periods each EGE reports values
        zarr_ids: set[str] = set()  # unique IDs of EGEs in Zarr files
        review: dict[str, list[pd.DataFrame]] = {}  # excluded rows by review file

        # Process one raw file at a time (any error names the file)
        for path in run.files:
            period = path.stem
            period_start = get_period_bounds(period, self.TZ)[0]
            try:
                # Build dataframe of EG ("energy generation") values
                df_eg = load_df_from_file(path).rename(columns=self.column_mapping)
                df_eg["id"] = self._get_global_ids(
                    codes=df_eg[self.code_col] if self.code_col else None,
                    names=df_eg[self.name_col],
                )
                df_eg, kept_out = self._clean_file(df_eg, period)  # HOOK!
                for name, rows in kept_out.items():
                    review.setdefault(name, []).append(rows)

                # Get EGEs' rows for STAC (one STAC Item per EGE variant)
                rows = df_eg[["id", *self.ege_sysop_columns]].drop_duplicates()
                # --- 1. compute a hash per row (hash = unique num calculated from row values)
                row_hashes = pd.util.hash_pandas_object(rows, index=False)
                # --- 2. aggregate all row hashes for one EGE into a single frozenset
                file_signatures = row_hashes.groupby(rows["id"]).agg(frozenset)
                # --- 3. find which EGEs actually changed vs last file (hash same/different?)
                is_changed = file_signatures.ne(
                    last_signatures.reindex(file_signatures.index)
                )
                # --- 4. if a change occurred, add the EGE's rows with a new start time
                changed_rows = rows[rows["id"].isin(file_signatures.index[is_changed])]
                df_ege_sysop = pd.concat(
                    [df_ege_sysop, changed_rows.assign(since=period_start)],
                    ignore_index=True,
                )
                # --- 5. update last_signatures' frozenset of hashes (for next comparison)
                last_signatures = file_signatures.combine_first(last_signatures)

                # Build Icechunk (Zarr) dataframe with 3 columns (id, timestamp, value)
                df_zarr, kept_out = self._prepare_for_zarr(df_eg, period)  # HOOK!
                self._check_zarr_rows(df_zarr, start=period_start, step=step)
                ic_writer.add(df_zarr["id"], df_zarr["timestamp"], df_zarr["value"])

                zarr_ids.update(df_zarr["id"])
                totals_file = df_zarr.groupby("id")["value"].sum()
                totals = totals.add(totals_file, fill_value=0.0)
                for ege_id in df_zarr.dropna(subset=["value"])["id"].unique():
                    active_periods.setdefault(ege_id, set()).add(period)

                for name, rows in kept_out.items():
                    review.setdefault(name, []).append(rows)

            except Exception as e:
                e.add_note(f"Raw file: {path}")  # incl path info before raising error
                raise

        msg = f"{self.DATASET.sysop} {self.release}: {file_periods[0]} to {file_periods[-1]}"
        snapshot = ic_writer.finish(message=msg)
        if self.publish and not ic_writer.reused:
            logger.warning(
                f"Release '{self.release}' wrote new objects: readers reach them through "
                f"{storage.href} only once new temporary links are signed for them."
            )
        self._write_review(review, run.name)

        # Step 3: STAC records (one Item per EGE variant, one Collection for the dataset)
        df_stac = self._prepare_for_stac(
            df_ege_locators,
            df_ege_sysop,
            pd.Series(active_periods, dtype=object),
            totals,
        )
        self._log_unjoined_ids(zarr_ids=zarr_ids, stac_ids=df_stac["id"])
        stac_builder = EnergyStacBuilder(
            dataset=self.DATASET,
            release=self.release,
            storage=storage,
            snapshot=snapshot,
            tres_iso=tres_iso,
        )
        items = stac_builder.build_items(df_stac, ic_writer.spans(), tz=self.TZ)
        collection = stac_builder.build_collection(
            items, entities=ic_writer.entities, times=ic_writer.times
        )
        validate(collection, items)
        write_stac(Path(self.output_dir, "stac"), collection, items)
        if self.publish and self.publish_cfg.route == "lsdf":
            drop_stac(self.publish_cfg.lsdf.dst_dir_inbox, collection, items)
        elif self.publish:
            publish_stac(self.publish_cfg.s3.url_stac_api, collection, items)

        return df_ege_locators

    # ------------------------------------------------------------------
    # HOOKS (operator-specific)
    # ------------------------------------------------------------------
    def _get_own_coordinates(self, df_ege_run: pd.DataFrame) -> pd.DataFrame:
        """Add the operator's own coordinates to its EGE rows (from its location data).

        Without coordinate finding (not `name_matchable`), the result must have
        its layout: one row per EGE, with the 'sysop.*' columns, "lat" and "lon".

        Args:
            df_ege_run (pd.DataFrame): The run's distinct EGE rows, coordinate finding's
                columns in raw names (s. `Run.df`).

        Returns:
            pd.DataFrame: The rows with the operator's coordinates; unchanged by default.
        """
        return df_ege_run

    def _clean_file(
        self, df_eg: pd.DataFrame, period: str
    ) -> tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
        """Check and clean one raw file's rows before they are brought into the layout.

        Args:
            df_eg (pd.DataFrame): A raw file's rows, in layout names, with their "id".
            period (str): The local period the file holds, e.g. '2025-07'.

        Returns:
            tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
                df_eg: The rows to process (unchanged by default), and
                kept_out: the rows kept out of it for review, by review file name
                    (e.g. {"repeated_rows": ...}).
        """
        return df_eg, {}

    @abstractmethod
    def _prepare_for_zarr(
        self, df_eg: pd.DataFrame, period: str
    ) -> tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
        """Bring a raw file's rows into ZARR_COLS layout ("id", UTC "timestamp", "value").

        After it, the base class checks df_zarr's time steps & IDs (`_check_zarr_rows`).
        Child classes need to check if time steps lie in the file's period themselves.

        Args:
            df_eg (pd.DataFrame): A raw file's cleaned rows (s. `_clean_file`).
            period (str): The local period the file holds, e.g. '2025-07'.

        Returns:
            tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
                df_zarr: The generation data in Zarr format, and
                kept_out: the rows kept out of it for review, by review file name
                    (e.g. {"repeated_hour_rows": ...}).
        """

    def _prepare_for_stac(
        self,
        df_ege_locators: pd.DataFrame,
        df_ege_sysop: pd.DataFrame,
        active_periods: pd.Series,
        totals: pd.Series,
    ) -> pd.DataFrame:
        """Bring the EGEs into the STAC_COLS layout, one row per EGE variant (STAC Item).

        STAC column definitions shared by all operators:
        - "id": the sysop's code, else its name (s. `_get_global_ids`),
        - "entity_ids": operator's own (s. `_get_own_ids`) and locator's (s. `entity_ids`),
        - "lat", "lon", "region", "geometry": operator's own (from `_get_stac_fields`) if
          given, else a point, else region's/country's polygon = same for an EGE's variants.
        - "entity_name": variant's raw name (coordinate finding's without raw rows) unless
          given by `_get_stac_fields`.
        - "providers", "links": the sources of its location and manually defined fuel (s.
          `_get_providers`, `_get_links`).
        The rest comes from `_get_stac_fields` and STAC_DEFAULTS where the former provides
        none.
        An EGE's consecutive variants are merged where none of STAC_SPLIT_COLS changes
        (e.g. a new capacity is defined), the later one's other values winning.

        Args:
            df_ege_locators (pd.DataFrame): The EGEs as coordinate finding returns them, with
                their "id".
            df_ege_sysop (pd.DataFrame): The EGEs' own rows from the raw files, anew "since"
                they change.
            active_periods (pd.Series): The periods each EGE reports values in, by its ID.
            totals (pd.Series): Each EGE's total generation, by its ID.

        Returns:
            pd.DataFrame: The EGE variants in the STAC_COLS layout.

        Raises:
            ValueError: If `_get_stac_fields` gives a variant ("id", "since") twice.
        """
        # 1. Extract STAC Item metadata from sysop and coordinate finding dataframes
        df_ege_l = df_ege_locators.copy()  # short name here to avoid lines breaks...
        df_ege_l = df_ege_l.assign(entity_name=df_ege_l[SYSOP_NAME_COL])
        df_ege_l = df_ege_l.drop_duplicates(subset="id")  # an EGE in several res

        df_stac_fields = self._get_stac_fields(  # HOOK!
            df_ege_locators=df_ege_l,
            df_ege_sysop=df_ege_sysop,
            active_periods=active_periods,
            totals=totals,
        )
        if (twice := df_stac_fields.index.duplicated()).any():
            raise ValueError(
                f"`_get_stac_fields` gives {int(twice.sum())} EGE variants more than one "
                f"row, e.g. {sorted(set(df_stac_fields.index[twice]))[:5]}: one Item "
                "each expected."
            )

        # 2. Define EGE variants that will later become STAC Items
        # --- 1. give each variant its raw name at the start of its file, unless already given
        df_ege_variants = df_ege_sysop.drop_duplicates(subset=["id", "since"])
        names = df_ege_variants.set_index(["id", "since"])[self.name_col]
        if "entity_name" not in df_stac_fields:
            df_stac_fields["entity_name"] = names
        df_stac_fields["entity_name"] = df_stac_fields["entity_name"].fillna(names)

        # --- 2. merge consecutive variants where the values in STAC_SPLIT_COLS do not change
        df_stac_fields = df_stac_fields.sort_index()
        key = df_stac_fields.reindex(columns=STAC_SPLIT_COLS).assign(
            entity_name=df_stac_fields["entity_name"].map(
                normalize_name, na_action="ignore"
            )
        )
        key = key.map(lambda v: repr(v) if isinstance(v, (str, list)) else "")
        variant = key.ne(key.groupby(level="id").shift()).any(axis=1).cumsum()
        df_stac_fields = df_stac_fields.reset_index()
        since = df_stac_fields.groupby(variant.to_numpy())["since"].transform("first")
        df_stac_fields = (
            df_stac_fields.assign(since=since).groupby(variant.to_numpy()).tail(1)
        )

        drop_cols = [c for c in df_stac_fields.columns if c in df_ege_l and c != "id"]
        df_ege_l = df_ege_l.drop(columns=drop_cols)
        df_ege_l = df_ege_l.merge(df_stac_fields, on="id", how="left")
        df_ege_l["entity_name"] = df_ege_l["entity_name"].fillna(
            df_ege_l[SYSOP_NAME_COL]  # EGEs without raw rows
        )
        df_ege_l["entity_ids"] = entity_ids(df_ege_l, own=self._get_own_ids(df_ege_l))

        # 3. Reformat to proper layout (only STAC columns, empty where sysop provides none)
        df_stac = df_ege_l.rename(columns={SYSOP_REGION_COL: "region"})
        df_stac = df_stac.reindex(columns=STAC_COLS)

        # 4. Fill in processor-specific defaults
        df_stac = df_stac.fillna(self.STAC_DEFAULTS)

        # 5. Define sources (needs the operator's own geometries) and geometry
        df_stac["providers"] = self._get_providers(df_ege_l)
        df_stac["links"] = self._get_links(df_ege_l)
        df_stac["geometry"] = geometries(
            df_stac, country=self.country, region_reg=self.region_reg
        )
        return df_stac

    @abstractmethod
    def _get_stac_fields(
        self,
        df_ege_locators: pd.DataFrame,
        df_ege_sysop: pd.DataFrame,
        active_periods: pd.Series,
        totals: pd.Series,
    ) -> pd.DataFrame:
        """Give each EGE variant's sysop-specific STAC fields, e.g. fuels, status.

        New variants of an EGE occur where specific EGE metadata (= values in STAC_SPLIT_COLS)
        changes. This is indicated by the timestamp in the "since" column. The timestamp
        is defined by the raw file name (if a day, YYYY-MM-DD; if a month, YYYY-MM-01).
        An EGE's first value in a file counts, so if a change occurs during a day / month,
        the new variant starts from the next file.
        `_prepare_for_stac` merges variants whose STAC_SPLIT_COLS stay the same.

        Args:
            df_ege_locators (pd.DataFrame): Dataframe with EGE info from coordinate finding,
                once per "id" with "entity_name".
            df_ege_sysop (pd.DataFrame): Dataframe with EGE info from sysop's raw EG files
                (s. `ege_sysop_columns`), its rows anew "since" they change.
            active_periods (pd.Series): The periods each EGE reports values in, by its ID.
            totals (pd.Series): Each EGE's total generation, by its ID.

        Returns:
            pd.DataFrame: Indexed by "id" and "since" (one row per variant), with
                any STAC_COLS (e.g. "fuel_type"); "entity_name" replaces the default.
                Further columns are available to `_get_own_ids`, "fuel_links" (s.
                `FuelTypeDefiner.map`) to `_get_links`.
        """

    def _get_own_ids(self, df_ege_locators: pd.DataFrame) -> dict[str, pd.Series]:
        """Give each EGE's IDs in the operator's own systems (STAC's energy:entity_ids).

        Args:
            df_ege_locators (pd.DataFrame): Dataframe with EGE info from coordinate finding,
                with their fields (s. `_get_stac_fields`).

        Returns:
            dict[str, pd.Series]: Map of ID system → each EGE's ID in it; by default
                the operator's code (e.g. {"cen": ...}).
        """
        return {
            self.DATASET.sysop: self._codes_as_text(df_ege_locators[SYSOP_CODE_COL])
        }

    # ------------------------------------------------------------------
    # HELPERS
    # ------------------------------------------------------------------
    @classmethod
    def _get_global_ids(cls, codes: pd.Series | None, names: pd.Series) -> pd.Series:
        """Give EGEs a readable ID unique across operators: '<sysop>-<code, else name>'.

        The key (its code as text, else its name) is written in lowercase ASCII with dashes,
        e.g. a CEN EGE with ID 1907 -> "cen-1907", a CEN EGE with only a name "BESS Andes"
        -> "cen-bess-andes". Key creation is reproducible (same key for an EGE in every run),
        so Zarr and STAC are joined correctly and a new EGE won't take an existing one's key.

        Args:
            codes (pd.Series | None): The EGEs' codes (missing for some), None if the
                operator has none.
            names (pd.Series): The EGEs' names.

        Returns:
            pd.Series: The EGEs' global IDs (e.g. "cen-1907"), missing without a key.

        Raises:
            ValueError: If two keys give the same ID (e.g. "BESS Andes", "BESS-ANDES").
        """
        if codes is None:  # an operator without codes: by name only
            codes = pd.Series(pd.NA, index=names.index)
        keys = cls._codes_as_text(codes).fillna(names.astype("string"))
        lookup = {
            key: f"{cls.DATASET.sysop}-{normalize_name(str(key)).replace(' ', '-')}"
            for key in keys.dropna().unique()
        }
        seen: dict[str, object] = {}
        for key, gid in lookup.items():
            if gid in seen:
                raise ValueError(
                    f"'{cls.DATASET.sysop}' EGE keys '{seen[gid]}' and '{key}' share the ID "
                    f"'{gid}'."
                )
            seen[gid] = key
        return keys.map(lookup)

    def _add_official_loc_columns(
        self, df_ege_run: pd.DataFrame, cols: list[str]
    ) -> pd.DataFrame:
        """Join the sysop's official locator columns to the EGE rows by ID as 'official.<col>'.

        This method is a helper for _get_own_coordinates and should only be called by child
        classes that have a self.df_official!
        To ensure correct matching, IDs are first cleaned via _codes_as_text and stripping
        (e.g. 28 = 28.0 = '28' or 'AFG1 ' = 'AFG1').

        Args:
            df_ege_run (pd.DataFrame): The run's distinct EGE rows (s. `Run.df`), with IDs in
                `code_col`.
            cols (list[str]): The list of locator columns to join (from child `df_official`).

        Returns:
            pd.DataFrame: The rows with "official.id" and the 'official.<col>' columns
                added. Values are empty where an EGE isn't in the locator (or has no ID).

        Raises:
            TypeError: If the operator has no official locator (`df_official`).
        """
        if self.df_official is None:
            raise TypeError(
                f"{type(self).__name__} has no official locator (`df_official`)."
            )

        # rename locator columns to include "official." prefix
        df_loc = self.df_official[["id", *cols]].rename(
            columns=lambda c: f"{OFFICIAL_LOCATOR}.{c}"
        )

        # clean ID columns of both Dataframes for matching
        df_loc_key = self._codes_as_text(df_loc[f"{OFFICIAL_LOCATOR}.id"]).str.strip()
        df_loc = df_loc.assign(_key=df_loc_key).dropna(subset="_key")

        df_ege_run_key = self._codes_as_text(df_ege_run[self.code_col]).str.strip()
        df_ege_run = df_ege_run.assign(_key=df_ege_run_key)

        # "left"-join Dataframes, so that EGEs not in the locator keep empty values
        return df_ege_run.merge(df_loc, on="_key", how="left").drop(columns="_key")

    @staticmethod
    def _codes_as_text(codes: pd.Series) -> pd.Series:
        """Write codes as text, however numbers were read (116, 116.0, '116' -> '116').

        Args:
            codes (pd.Series): The EGEs' IDs (missing for some), e.g. 116.0 or 'AMBA'.

        Returns:
            pd.Series: The IDs as text, missing where an EGE has none.
        """
        num = pd.to_numeric(codes, errors="coerce")
        whole = num.where(num % 1 == 0).astype("Int64").astype("string")
        return whole.fillna(codes.astype("string"))  # e.g. 'AMBA', '48W000000ABC1234'

    @staticmethod
    def _check_zarr_rows(
        df_zarr: pd.DataFrame, start: pd.Timestamp, step: pd.Timedelta
    ) -> None:
        """Raise if a file's Zarr rows lack IDs, or steps are off the grid or twice.

        Shared by all operators, after `_prepare_for_zarr`. Whether the rows lie in
        the file's period is left to the operator: CEN reports one hour in the next
        day's file.

        Args:
            df_zarr (pd.DataFrame): The file's rows in the ZARR_COLS layout (UTC).
            start (pd.Timestamp): The file's period start (UTC), the time grid's origin.
            step (pd.Timedelta): The time step, e.g. 1 hour.

        Raises:
            DataStructureError: If a row has no EGE ID, a timestamp is missing or off
                the time grid, or an EGE's time step is given twice.
        """
        if (no_id := df_zarr["id"].isna()).any():
            raise DataStructureError(
                f"{int(no_id.sum())} rows without an EGE ID "
                "(neither a code nor a name)."
            )

        timestamps = df_zarr["timestamp"]
        off_grid = ((timestamps - start) % step != pd.Timedelta(0)) | timestamps.isna()
        if off_grid.any():
            raise DataStructureError(
                f"{int(off_grid.sum())} timestamps missing or off the time grid, e.g. "
                f"{sorted(set(timestamps[off_grid].astype(str)))[:3]}."
            )

        if (twice := df_zarr.duplicated(subset=["id", "timestamp"])).any():
            raise DataStructureError(
                f"{int(twice.sum())} EGE time steps given twice, e.g. "
                f"{df_zarr.loc[twice, ['id', 'timestamp']].head(3).to_dict('records')}."
            )

    def _write_review(self, review: dict[str, list[pd.DataFrame]], run: str) -> None:
        """Write the rows kept out of the data to `<output_dir>/review/<name>_<run>.csv`.

        Args:
            review (dict[str, list[pd.DataFrame]]): The rows, by review file name.
            run (str): The run's name, e.g. "1h".
        """
        for name, parts in review.items():
            rows = pd.concat(parts, ignore_index=True)
            if not rows.empty:  # only files with content
                write_df_to_csv(rows, Path(self.output_dir, "review", f"{name}_{run}"))

    def _get_providers(self, df_ege: pd.DataFrame) -> list[list[Provider]]:
        """Give each EGE variant's providers besides the dataset's own: its location's.

        That's the locator that found the EGE (the operator's own: LOCATION_PROVIDER), or
        Natural Earth if none did, as its geometry is then a polygon (s. `geometries`).

        Args:
            df_ege (pd.DataFrame): The EGE variants with coordinate finding's and
                `_get_stac_fields`' columns.

        Returns:
            list[list[Provider]]: Each row's providers.
        """
        locators = {
            OFFICIAL_LOCATOR: [self.LOCATION_PROVIDER]
            if self.LOCATION_PROVIDER
            else [],
            "gem": [GEM],
            "ppdb": [PPM]
            if self.OPERATOR_INFO.get("pipeline") == "entsoe"
            else [OSMPP],
            "osm": [OSM],
        }

        df = df_ege.reindex(columns=["match_method", "lat", "geometry"])
        return [
            [NATURAL_EARTH]
            if pd.isna(lat) and not isinstance(geometry, BaseGeometry)
            else locators.get(str(method).split("_")[0], [])
            for method, lat, geometry in df.itertuples(index=False)
        ]

    def _get_links(self, df_ege: pd.DataFrame) -> list[dict[str, list[Link]]]:
        """Give each EGE variant's links to the pages its values come from, by their use.

        - "Location": the EGE's page in GEM or OSM, if found there (or in osm-powerplants,
          whose IDs are OSM's; powerplantmatching has no pages).
        - "Fuel type": the pages stating a manually defined fuel (s. `CitedFuels`).

        Args:
            df_ege (pd.DataFrame): The EGE variants with coordinate finding's and
                `_get_stac_fields`' columns.

        Returns:
            list[dict[str, list[Link]]]: Each row's map of use → links.
        """
        names = {"gem": GEM.name, "osm": OSM.name}
        if self.OPERATOR_INFO.get("pipeline") != "entsoe":
            names["ppdb"] = OSM.name

        links: list[dict[str, list[Link]]] = []
        for row in df_ege.to_dict("records"):
            uses: dict[str, list[Link]] = {}
            locator = str(row.get("match_method")).split("_")[0]
            if locator in names:
                url = (
                    f"https://www.openstreetmap.org/{row['ppdb.id']}"  # e.g. "way/123"
                    if locator == "ppdb"
                    else row[f"{locator}.url"]
                )
                link = Link(names[locator], title=row[f"{locator}.name"], url=url)
                uses["Location"] = [link]
            if isinstance(row.get("fuel_links"), list):
                uses["Fuel type"] = row["fuel_links"]
            links.append(uses)
        return links

    @staticmethod
    def _log_unjoined_ids(zarr_ids: set[str], stac_ids: pd.Series) -> None:
        """Log the EGE IDs only one of Zarr and STAC has, as both must have them all.

        Args:
            zarr_ids (set[str]): The distinct IDs in the Zarr data.
            stac_ids (pd.Series): The IDs in the STAC data.
        """
        stac_ids = set(stac_ids.dropna())
        for unjoined, problem in (
            (
                zarr_ids - stac_ids,
                "are in the Zarr data but have no STAC record (coordinate finding "
                "didn't return them)",
            ),
            (
                stac_ids - zarr_ids,
                "have a STAC record but no row in the Zarr data (none of their raw rows "
                "reached the data, e.g. all kept out by `_clean_file`)",
            ),
        ):
            if unjoined:
                logger.error(f"{len(unjoined)} EGEs {problem}: {sorted(unjoined)[:10]}")

    # ------------------------------------------------------------------
    # HELPERS FOR CHILD CLASSES
    # ------------------------------------------------------------------
    @staticmethod
    def _check_totals(before: pd.Series, after: pd.Series) -> None:
        """Raise if a reshaping step changed an EGE's total: no value lost or added.

        Args:
            before (pd.Series): Each EGE's total before the step, indexed by its ID.
            after (pd.Series): Each EGE's total after the step, indexed by its ID.

        Raises:
            ValueError: If an EGE's totals differ (beyond float rounding).
        """
        before, after = before.align(after, fill_value=0.0)
        changed = ~np.isclose(before.to_numpy(float), after.to_numpy(float))
        if changed.any():
            diff = (after - before)[changed]
            raise ValueError(
                f"Totals changed for {int(changed.sum())} EGEs: "
                f"{diff.head(5).round(3).to_dict()}"
            )
