"""STAC RECORDS.

Describe a release as STAC records: a Collection's dataset-level fields, which any kind of
data has (s. `build_collection_base`), the energy datasets' Collection with one Item per
energy generating entity (EGE, s. `EnergyStacBuilder`), the weather datasets' Collection
with one Item per HEALPix level (s. `WeatherStacBuilder`), and checking, writing and
publishing them.
"""

import json
import math
import re
import shutil
import subprocess
import tomllib
from abc import ABC, abstractmethod
from contextlib import suppress
from dataclasses import dataclass, field, replace
from functools import cache
from pathlib import Path
from typing import Any, Self

import numpy as np
import pandas as pd
import requests
from loguru import logger
from pystac.errors import STACValidationError
from pystac.validation import validate_dict
from shapely.geometry import shape

from rbc.publish.icechunk_store import StorageInfo

JSON = dict[str, Any]  # a JSON object, e.g. a STAC Collection or Item

# STAC-related global variables (incl. extension schemas)
STAC_VERSION = "1.0.0"
VERSION_EXT = "https://stac-extensions.github.io/version/v1.2.0/schema.json"
ENERGY_EXT = (
    "https://energybench-association.github.io/stac-extension-energy/v0.1.0/schema.json"
)
THEMES_EXT = "https://stac-extensions.github.io/themes/v1.0.0/schema.json"
ITEM_ASSETS_EXT = "https://stac-extensions.github.io/item-assets/v1.0.0/schema.json"
DATACUBE_EXT = "https://stac-extensions.github.io/datacube/v2.2.0/schema.json"
SCIENTIFIC_EXT = "https://stac-extensions.github.io/scientific/v1.0.0/schema.json"
PROCESSING_EXT = "https://stac-extensions.github.io/processing/v1.2.0/schema.json"

# The project's metadata: name and version of the software that processes the data
PYPROJECT = Path(Path(__file__).resolve().parents[2], "pyproject.toml")

# The energy extension's Item properties (= df_stac columns), written by `EnergyStacBuilder`
ENERGY_FIELDS = [
    "entity_name",
    "entity_type",
    "facility_name",
    "group_name",
    "operator",
    "entity_ids",
    "fuel_type",
    "fuel_subtype",
    "hybrid_fuel_types",
    "generation_capacity",
    "storage_power",
    "status",
    "measurement_type",
]
# The fields summarized as value lists in the Collection (for filtering a search)
SUMMARY_FIELDS = ["fuel_type", "entity_type", "status", "measurement_type"]

# World bounding box, for a global dataset
WORLD_BBOX = [-180.0, -90.0, 180.0, 90.0]


@dataclass(frozen=True)
class DatasetInfo(ABC):
    """What a dataset's Collections say about its source, license and processing.

    Shared by every kind of data; what names the dataset is the subclass's, e.g. the
    system operator (s. `EnergyDatasetInfo`) or the model (s. `WeatherDatasetInfo`),
    reached through `name` and `long_name`.

    A dataset can come in several temporal resolutions, so its title, description,
    lineage and values name the resolution as `{tres_verbose}`, e.g. "hourly" or
    "15-minute", or as `{Tres_verbose}` at the start of a sentence (s. `for_resolution`).

    Attributes:
        title (str): Its title, e.g. "CEN (Chile) {tres_verbose} generation per
            plant".
        description (str): Its description, incl. license terms.
        license (str): The STAC license value, e.g. "proprietary" for terms of use.
        license_url (str): Link to the license's terms.
        providers (list[JSON]): STAC providers, e.g. the operator as "licensor" and the
            "EnergyBench Association" as "processor".
        citation (str): How to cite the data (the scientific extension's citation).
        lineage (str): How the source's data was changed: the processing extension's
            lineage, on the "processor" provider, also closing the description.
        values (str): What the repository's `values` hold, e.g. "{Tres_verbose}
            gross generation (MW)".
        countries (dict[str, str]): The countries it covers: ISO 3166-1 alpha-2 code → name,
            e.g. {"CL": "Chile"}.
        continents (list[str]): The continents it covers, e.g. ["South America"].
        keywords (list[str]): Extra keywords, e.g. the country; the resolution is
            added to them.
        license_notice_url (str | None): Link to where the source states its license,
            if not at `license_url`. Defaults to None.
    """

    title: str
    description: str
    license: str
    license_url: str
    providers: list[JSON]
    citation: str
    lineage: str
    values: str
    countries: dict[str, str]
    continents: list[str]
    keywords: list[str] = field(default_factory=list)
    license_notice_url: str | None = None

    @property
    @abstractmethod
    def name(self) -> str:
        """Give the dataset's short name, as its Collection ID and themes use it.

        Returns:
            str: The name, e.g. "cen" or "barra2_r2".
        """

    @property
    @abstractmethod
    def long_name(self) -> str:
        """Give the dataset's long name, as its themes use it.

        Returns:
            str: The name, e.g. "Coordinador Eléctrico Nacional (CEN)".
        """

    def for_resolution(self, tres_iso: str) -> Self:
        """Fill the texts in for one temporal resolution.

        Args:
            tres_iso (str): The resolution as an ISO 8601 duration, e.g. "PT1H", "PT15M".

        Returns:
            Self: A copy whose texts name the resolution in words, e.g. "hourly" or
                "15-minute", and whose keywords end with it. A subclass's own fields
                carry over (s. `WeatherDatasetInfo`).

        Raises:
            ValueError: If the resolution isn't a number of minutes, hours or days.
        """
        if match := re.fullmatch(r"PT(\d+)([HM])", tres_iso):
            count, unit = int(match[1]), {"H": "hour", "M": "minute"}[match[2]]
        elif match := re.fullmatch(r"P(\d+)D", tres_iso):
            count, unit = int(match[1]), "day"
        else:
            raise ValueError(
                f"'{tres_iso}' isn't a resolution such as 'PT1H' or 'PT15M'."
            )
        if count == 1 and unit != "minute":
            tres_verbose = "hourly" if unit == "hour" else "daily"
        else:
            tres_verbose = f"{count}-{unit}"  # as in "15-minute generation"
        words = {
            "tres_verbose": tres_verbose,
            "Tres_verbose": tres_verbose.capitalize(),
        }
        return replace(
            self,
            title=self.title.format(**words),
            description=self.description.format(**words),
            lineage=self.lineage.format(**words),
            values=self.values.format(**words),
            keywords=[*self.keywords, tres_verbose],
        )


@cache
def get_software() -> dict[str, str]:
    """Define the STAC processing:software as project name and version plus git commit.

    Read from the checked-out pyproject.toml, so both match the code that runs (an
    editable install's metadata keeps the version it was installed with). The version
    alone isn't raised per change, so the commit tells which code produced a release,
    e.g. "0.0.1+g4176167" (a PEP 440 local version).

    Returns:
        dict[str, str]: The processing extension's software, e.g. {"RenewBench-Crawler":
            "0.0.1+g4176167"}. Fallback: import package's name and "unknown" without
            pyproject.toml; version without "+g<commit>" outside a git checkout.
    """
    try:
        project = tomllib.loads(PYPROJECT.read_text())["project"]
        name, package = project["name"], project["version"]

    except (OSError, KeyError, tomllib.TOMLDecodeError):
        name, package = __name__.split(".")[0], "unknown"

    try:
        commit = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=Path(__file__).parent,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return {name: package}  # no git checkout or no git exists

    return {name: f"{package}+g{commit}" if commit else package}


# ------------------------------------------------------------------
# BUILDING (general)
# ------------------------------------------------------------------
def build_collection_base(dataset: DatasetInfo, release: str, cid: str) -> JSON:
    """Build a Collection's dataset-level fields, the same for any kind of data.

    What the dataset says about itself: title, description (incl. lineage), license and
    license links, providers (processing extension), version, citation.
    What the data looks like (extent, summaries, datacube, assets, Item links)
    is added by a builder for the specific kind of data (e.g. `EnergyStacBuilder` for EG).

    Args:
        dataset (DatasetInfo): The dataset, its texts filled in (s. `for_resolution`).
        release (str): The release, e.g. "v0.1.0".
        cid (str): The Collection's ID (s. `_collection_id`).

    Returns:
        JSON: The Collection's fields, with the extensions they use and the license
            links.

    Raises:
        ValueError: If no provider is a "processor", to hold the lineage.
    """
    processing = {
        "processing:lineage": dataset.lineage,  # for "processor" provider (= EnergyBench)
        "processing:software": get_software(),
    }
    providers = [
        {**p, **processing} if "processor" in p.get("roles", []) else p
        for p in dataset.providers
    ]
    if providers == dataset.providers:
        raise ValueError(
            f"'{dataset.name}' has no 'processor' provider for its lineage."
        )

    license_links = [
        {
            "rel": "license",
            "href": dataset.license_url,
            "type": "text/html",
            "title": "License",
        }
    ]
    if dataset.license_notice_url:
        license_links.append(
            {
                "rel": "license",
                "href": dataset.license_notice_url,
                "type": "text/html",
                "title": "License notice of the source",
            }
        )
    return {
        "type": "Collection",
        "id": cid,
        "stac_version": STAC_VERSION,
        "stac_extensions": [VERSION_EXT, SCIENTIFIC_EXT, PROCESSING_EXT],
        "title": f"{dataset.title} — release {release}",
        "description": f"{dataset.description.rstrip()}\n\n{dataset.lineage}",
        "license": dataset.license,
        "providers": providers,
        "version": release,
        "deprecated": False,
        "sci:citation": dataset.citation,
        "links": license_links,
    }


# ------------------------------------------------------------------
# BUILDING (energy)
# ------------------------------------------------------------------
@dataclass(frozen=True)
class EnergyDatasetInfo(DatasetInfo):
    """What an energy dataset's Collections say, beyond what any dataset's do.

    Attributes:
        sysop (str): The system operator's short name, e.g. "cen". Also the key the raw
            data and the shared resources are found under (s. `EnergyProcessor`).
        sysop_long (str): Its long name, e.g. "Coordinador Eléctrico Nacional (CEN)".
    """

    # Keyword-only, so they may follow `DatasetInfo`'s defaulted fields
    sysop: str = field(kw_only=True)
    sysop_long: str = field(kw_only=True)

    @property
    def name(self) -> str:
        """Give the operator's short name.

        Returns:
            str: `sysop`, e.g. "cen".
        """
        return self.sysop

    @property
    def long_name(self) -> str:
        """Give the operator's long name.

        Returns:
            str: `sysop_long`, e.g. "Coordinador Eléctrico Nacional (CEN)".
        """
        return self.sysop_long


class EnergyStacBuilder:
    """Builds the STAC records of one release of an energy dataset, in one resolution.

    One Item per EGE with the energy extension's fields, and one Collection summarizing
    them and describing the release's Icechunk repository ('values[entity_id, time]' in
    MW). The Collection's dataset-level fields come from `build_collection_base`.

    Attributes:
        dataset (EnergyDatasetInfo): The dataset, its texts filled in for the
            resolution.
        release (str): The release, e.g. "v0.1.0".
        storage (StorageInfo): Where the release's repository lives.
        snapshot (str): The release tag's snapshot ID.
        tres_iso (str): The repository's resolution as an ISO 8601 duration, e.g. "PT1H".
        cid (str): The Collection's ID, e.g. "cen-pt1h__v0.1.0".
    """

    def __init__(
        self,
        dataset: EnergyDatasetInfo,
        release: str,
        storage: StorageInfo,
        snapshot: str,
        tres_iso: str,
    ) -> None:
        """Initialize the builder.

        Args:
            dataset (EnergyDatasetInfo): The dataset (s. `DatasetInfo.for_resolution`).
            release (str): The release, e.g. "v0.1.0".
            storage (StorageInfo): Where the release's repository lives.
            snapshot (str): The release tag's snapshot ID.
            tres_iso (str): The repository's resolution as an ISO 8601 duration, e.g.
                "PT1H".
        """
        self.dataset = dataset.for_resolution(tres_iso)
        self.release = release
        self.storage = storage
        self.snapshot = snapshot
        self.tres_iso = tres_iso
        self.cid = _collection_id(dataset.name, tres_iso, release)

    def build_items(self, df_stac: pd.DataFrame, spans: pd.DataFrame) -> list[JSON]:
        """Build one Item per EGE that has any value in the release.

        An EGE without a single value has no time span to describe, so it gets no Item;
        it is logged by ID.

        Args:
            df_stac (pd.DataFrame): One row per EGE: "id", "geometry" (GeoJSON) and the
                energy fields (s. ENERGY_FIELDS) it has; empty values are left out.
            spans (pd.DataFrame): Each EGE's "start" and "end" (UTC), indexed by its ID.

        Returns:
            list[JSON]: The Items, in the order of `df_stac`, linked as files of a static
                catalog (s. `write_stac`).

        Raises:
            ValueError: If an EGE has no geometry.
        """
        df = df_stac.join(spans, on="id")
        if (empty := df["start"].isna()).any():
            logger.warning(
                f"{int(empty.sum())} EGEs have no value at all, so no Item: "
                f"{df.loc[empty, 'id'].tolist()[:10]}"
            )
            df = df[~empty]
        if (no_geom := df["geometry"].isna()).any():
            raise ValueError(
                f"EGEs without geometry: {df.loc[no_geom, 'id'].tolist()[:5]}"
            )

        created = _utc_to_iso(pd.Timestamp.now(tz="UTC"))
        return [self._build_item(row, created) for _, row in df.iterrows()]

    def build_collection(
        self, items: list[JSON], entities: list[str], times: pd.DatetimeIndex
    ) -> JSON:
        """Build the release's Collection, summarizing its Items and describing its data.

        Args:
            items (list[JSON]): The release's Items (s. `build_items`).
            entities (list[str]): The repository's `entity_id` values, in order.
            times (pd.DatetimeIndex): The repository's `time` axis (UTC, naive).

        Returns:
            JSON: The Collection, linked as the root of a static catalog (s.
                `write_stac`).

        Raises:
            ValueError: If no provider is a "processor", to hold the lineage.
        """
        base = build_collection_base(self.dataset, self.release, self.cid)

        props = [it["properties"] for it in items]
        summaries: JSON = {}
        for f in SUMMARY_FIELDS:  # only those any Item has (STAC forbids empty lists)
            if values := sorted(
                {p[f"energy:{f}"] for p in props if f"energy:{f}" in p}
            ):
                summaries[f"energy:{f}"] = values
        capacities = [
            p["energy:generation_capacity"]
            for p in props
            if "energy:generation_capacity" in p
        ]
        if capacities:
            summaries["energy:generation_capacity"] = {
                "minimum": min(capacities),
                "maximum": max(capacities),
            }

        bboxes = [it["bbox"] for it in items]
        bbox = [
            min(b[0] for b in bboxes),
            min(b[1] for b in bboxes),
            max(b[2] for b in bboxes),
            max(b[3] for b in bboxes),
        ]
        interval = [
            min(p["start_datetime"] for p in props),
            max(p["end_datetime"] for p in props),
        ]
        return {
            **base,
            "stac_extensions": [
                *base["stac_extensions"],
                THEMES_EXT,
                ENERGY_EXT,
                ITEM_ASSETS_EXT,
                DATACUBE_EXT,
            ],
            "keywords": ["generation", self.release, *self.dataset.keywords],
            # the domain, then what the website's Browse filters offer (s. STAC contract)
            "themes": [
                {
                    "scheme": "https://energybench.org/domains",
                    "concepts": [{"id": "generation"}],
                },
                {
                    "scheme": "https://energybench.org/system-operators",
                    "concepts": [
                        {"id": self.dataset.sysop, "title": self.dataset.sysop_long}
                    ],
                },
                {
                    "scheme": "https://energybench.org/countries",  # ISO 3166-1 alpha-2
                    "concepts": [
                        {"id": code, "title": name}
                        for code, name in self.dataset.countries.items()
                    ],
                },
                {
                    "scheme": "https://energybench.org/continents",
                    "concepts": [  # e.g. "south-america", "South America"
                        {"id": name.lower().replace(" ", "-"), "title": name}
                        for name in self.dataset.continents
                    ],
                },
            ],
            "extent": {
                "spatial": {"bbox": [bbox]},
                "temporal": {"interval": [interval]},
            },
            "summaries": summaries,
            "cube:dimensions": {
                "entity_id": {
                    "type": "entity",
                    "description": "Energy generating entity: its STAC Item's ID.",
                    "values": entities,
                },
                "time": {
                    "type": "temporal",
                    "description": "Start of the time step (UTC).",
                    "extent": [_utc_to_iso(times[0]), _utc_to_iso(times[-1])],
                    "step": self.tres_iso,  # the datacube's name for it
                },
            },
            "cube:variables": {
                "values": {
                    "type": "data",
                    "dimensions": ["entity_id", "time"],
                    "unit": "MW",
                    "description": f"{self.dataset.values}; missing where not reported.",
                }
            },
            "item_assets": {
                "data": {
                    "type": "application/vnd.icechunk",
                    "roles": ["data"],
                    "title": "Icechunk repository",
                    "description": "The release's repository: the Item's entity's data "
                    "is 'values' at its 'icechunk:entity_id'.",
                }
            },
            "assets": {
                "data": {
                    **_icechunk_repo_as_asset(
                        self.storage, self.release, self.snapshot
                    ),
                    "description": f"All entities' data: 'values[entity_id, time]', "
                    f"{self.dataset.values.lower()}.",
                }
            },
            "links": [
                *base["links"],
                {
                    "rel": "root",
                    "href": "./collection.json",
                    "type": "application/json",
                },
                *(
                    {
                        "rel": "item",
                        "href": f"./items/{it['id']}.json",
                        "type": "application/geo+json",
                    }
                    for it in items
                ),
            ],
        }

    def _build_item(self, row: pd.Series, created: str) -> JSON:
        """Build one EGE's Item.

        Args:
            row (pd.Series): The EGE's STAC data, with its "start" and "end".
            created (str): When the Item was created (ISO 8601, UTC).

        Returns:
            JSON: The Item.
        """
        geometry = row["geometry"]
        props: JSON = {
            "datetime": None,
            "start_datetime": _utc_to_iso(row["start"]),
            "end_datetime": _utc_to_iso(row["end"]),
            "created": created,
            "title": row["entity_name"],
            "version": self.release,
        }
        for name in ENERGY_FIELDS:
            value = row.get(name)
            if name == "entity_ids" and isinstance(value, str):
                value = json.loads(value)

            # leave out what's not given (None, NaN, empty list/dict)
            if value is None or value is pd.NA:
                continue
            if isinstance(value, float) and math.isnan(value):
                continue
            if isinstance(value, (list, tuple, dict)) and not value:
                continue

            # define as plain JSON values (not np/pd scalars or tuples)
            if isinstance(value, tuple):
                value = list(value)
            elif hasattr(value, "item"):  # np scalar
                value = value.item()

            props[f"energy:{name}"] = value

        data: JSON = {
            **_icechunk_repo_as_asset(self.storage, self.release, self.snapshot),
            "description": f"{self.dataset.values} of this entity: 'values' at entity_id "
            f"'{row['id']}', time in UTC.",
            "icechunk:entity_id": row["id"],
        }
        collection = {"href": "../collection.json", "type": "application/json"}
        return {
            "type": "Feature",
            "stac_version": STAC_VERSION,
            "stac_extensions": [VERSION_EXT, ENERGY_EXT],
            "id": row["id"],
            "collection": self.cid,
            "geometry": geometry,
            "bbox": list(shape(geometry).bounds),
            "properties": props,
            "assets": {"data": data},
            "links": [
                {"rel": "collection", **collection},
                {"rel": "parent", **collection},
                {"rel": "root", **collection},
            ],
        }


# ------------------------------------------------------------------
# BUILDING (weather)
# ------------------------------------------------------------------
@dataclass(frozen=True)
class WeatherDatasetInfo(DatasetInfo):
    """What a weather dataset's Collections say, beyond what any dataset's do.

    Attributes:
        model (str): The model's short name, e.g. "barra2_r2". Also the key its raw
            data, its weights and its repository are found under.
        model_long (str): Its long name, e.g. "BARRA2 regional reanalysis for
            Australia (R2)".
        source_grid (str): The grid the source comes on, e.g. "rotated lat/lon,
            0.11 degrees".
        native_resolution (str): The source's own time step as an ISO 8601 duration,
            e.g. "PT1H". A repository may hold a coarser one.
    """

    # Keyword-only, so they may follow `DatasetInfo`'s defaulted fields
    model: str = field(kw_only=True)
    model_long: str = field(kw_only=True)
    source_grid: str = field(kw_only=True)
    native_resolution: str = field(kw_only=True)

    @property
    def name(self) -> str:
        """Give the model's short name.

        Returns:
            str: `model`, e.g. "barra2_r2".
        """
        return self.model

    @property
    def long_name(self) -> str:
        """Give the model's long name.

        Returns:
            str: `model_long`, e.g. "BARRA2 regional reanalysis for Australia (R2)".
        """
        return self.model_long


@dataclass(frozen=True)
class CubeVariable:
    """One variable of the repository, as the datacube extension describes it.

    Attributes:
        name (str): Its name in the store, e.g. "1.5m_temperature".
        dimensions (list[str]): Its dimensions, in order, e.g. ["time", "cell"].
        unit (str): Its unit, e.g. "K".
        description (str): What it holds, incl. how it was aggregated.
    """

    name: str
    dimensions: list[str]
    unit: str
    description: str


@dataclass(frozen=True)
class VerticalDim:
    """One vertical axis of the repository, shared by the variables that have it.

    Attributes:
        name (str): The dimension's name, e.g. "level" or "height".
        values (list[float]): Its values, in the store's order.
        unit (str): Their unit, e.g. "hPa" or "m".
        description (str): What the axis is, e.g. "Pressure levels".
    """

    name: str
    values: list[float]
    unit: str
    description: str


@dataclass(frozen=True)
class LevelInfo:
    """One HEALPix level of the pyramid: what its group in the repository holds.

    Attributes:
        level (int): The HEALPix level, e.g. 8.
        group (str): Its group in the repository, as the store named it, e.g. "level_8".
        n_cells (int): How many cells it holds. A regional source covers only part of
            the level, so this is below the level's own 12 * 4**level.
        cell_extent (list[int]): Lowest and highest cell ID it holds.
        variables (list[str]): The variables written at this level.
    """

    level: int
    group: str
    n_cells: int
    cell_extent: list[int]
    variables: list[str]


@dataclass(frozen=True)
class StoreSummary:
    """What a release's repository holds, read from it to describe it.

    Attributes:
        levels (list[LevelInfo]): The pyramid's levels, coarsest first.
        variables (list[CubeVariable]): Every variable in the repository.
        vertical (list[VerticalDim]): Its vertical axes, empty for surface-only data.
        times (pd.DatetimeIndex): Its time axis (UTC, naive).
        bbox (list[float]): The area it covers, as STAC wants it: west, south, east,
            north (s. `bbox_from_coords`, `WORLD_BBOX`).
        order (str): The HEALPix cell ordering, from the groups' "healpix_order".
            Defaults to "nested", the only one the store writes.
    """

    levels: list[LevelInfo]
    variables: list[CubeVariable]
    vertical: list[VerticalDim]
    times: pd.DatetimeIndex
    bbox: list[float]
    order: str = "nested"


class WeatherStacBuilder:
    """Builds the STAC records of one release of a weather dataset, in one resolution.

    One Item per HEALPix level, naming the level's group in the release's Icechunk
    repository and describing its datacube, and one Collection summarizing the levels
    and describing the finest one, which the coarser levels are derived from. The
    Collection's dataset-level fields come from `build_collection_base`.

    Attributes:
        dataset (WeatherDatasetInfo): The dataset, its texts filled in for the
            resolution.
        release (str): The release, e.g. "v0.1.0".
        storage (StorageInfo): Where the release's repository lives.
        snapshot (str): The release tag's snapshot ID.
        tres_iso (str): The repository's resolution as an ISO 8601 duration, e.g. "PT1H".
        cid (str): The Collection's ID, e.g. "barra2_r2-pt1h__v0.1.0".
    """

    def __init__(
        self,
        dataset: WeatherDatasetInfo,
        release: str,
        storage: StorageInfo,
        snapshot: str,
        tres_iso: str,
    ) -> None:
        """Initialize the builder.

        Args:
            dataset (WeatherDatasetInfo): The dataset (s. `DatasetInfo.for_resolution`).
            release (str): The release, e.g. "v0.1.0".
            storage (StorageInfo): Where the release's repository lives.
            snapshot (str): The release tag's snapshot ID.
            tres_iso (str): The repository's resolution as an ISO 8601 duration, e.g.
                "PT1H".
        """
        self.dataset = dataset.for_resolution(tres_iso)
        self.release = release
        self.storage = storage
        self.snapshot = snapshot
        self.tres_iso = tres_iso
        self.cid = _collection_id(dataset.name, tres_iso, release)

    def build_items(self, summary: StoreSummary) -> list[JSON]:
        """Build one Item per HEALPix level the repository holds.

        Args:
            summary (StoreSummary): What the repository holds.

        Returns:
            list[JSON]: The Items, coarsest level first, linked as files of a static
                catalog (s. `write_stac`).

        Raises:
            ValueError: If the repository holds no level or no timestep.
        """
        if not summary.levels:
            raise ValueError(f"'{self.cid}' has no HEALPix level to describe.")
        if not len(summary.times):
            raise ValueError(f"'{self.cid}' has no timestep to describe.")

        created = _utc_to_iso(pd.Timestamp.now(tz="UTC"))
        levels = sorted(summary.levels, key=lambda lv: lv.level)
        return [self._build_item(level, summary, created) for level in levels]

    def build_collection(self, items: list[JSON], summary: StoreSummary) -> JSON:
        """Build the release's Collection, summarizing its levels and its data.

        Its datacube is the finest level's, the resolution the data was regridded to;
        the coarser levels are derived from it and are described by their own Items.

        Args:
            items (list[JSON]): The release's Items (s. `build_items`).
            summary (StoreSummary): What the repository holds.

        Returns:
            JSON: The Collection, linked as the root of a static catalog (s.
                `write_stac`).

        Raises:
            ValueError: If no provider is a "processor", to hold the lineage.
        """
        base = build_collection_base(self.dataset, self.release, self.cid)
        levels = sorted(summary.levels, key=lambda lv: lv.level)
        dimensions, variables = self._cube(levels[-1], summary)

        themes: list[JSON] = [
            {
                "scheme": "https://energybench.org/domains",
                "concepts": [{"id": "weather"}],
            },
            {
                "scheme": "https://energybench.org/weather-models",
                "concepts": [
                    {"id": self.dataset.model, "title": self.dataset.model_long}
                ],
            },
        ]
        # These two carry the domain the producer declares, not what the data covers:
        # which sources reach a place is a bounding box query on the spatial extent.
        # A source that declares nothing is left out, and STAC forbids an empty list.
        if self.dataset.countries:
            themes.append(
                {
                    "scheme": "https://energybench.org/countries",  # ISO 3166-1 alpha-2
                    "concepts": [
                        {"id": code, "title": name}
                        for code, name in self.dataset.countries.items()
                    ],
                }
            )
        if self.dataset.continents:
            themes.append(
                {
                    "scheme": "https://energybench.org/continents",
                    "concepts": [  # e.g. "oceania", "Oceania"
                        {"id": name.lower().replace(" ", "-"), "title": name}
                        for name in self.dataset.continents
                    ],
                }
            )

        return {
            **base,
            "stac_extensions": [
                *base["stac_extensions"],
                THEMES_EXT,
                ITEM_ASSETS_EXT,
                DATACUBE_EXT,
            ],
            "keywords": [
                "weather",
                "healpix",
                self.release,
                *self.dataset.keywords,
            ],
            "themes": themes,
            "extent": {
                "spatial": {"bbox": [summary.bbox]},
                "temporal": {
                    "interval": [
                        [
                            _utc_to_iso(summary.times[0]),
                            _utc_to_iso(summary.times[-1]),
                        ]
                    ]
                },
            },
            # What the dataset is, once, instead of on each of its levels
            "weather:source_grid": self.dataset.source_grid,
            "weather:native_resolution": self.dataset.native_resolution,
            "summaries": {
                "healpix:level": {
                    "minimum": levels[0].level,
                    "maximum": levels[-1].level,
                }
            },
            "cube:dimensions": dimensions,
            "cube:variables": variables,
            "item_assets": {
                "data": {
                    "type": "application/vnd.icechunk",
                    "roles": ["data"],
                    "title": "Icechunk repository",
                    "description": "The release's repository: the Item's level is the "
                    "group at its 'icechunk:group'.",
                }
            },
            "assets": {
                "data": {
                    **_icechunk_repo_as_asset(
                        self.storage, self.release, self.snapshot
                    ),
                    "description": f"Every level of the pyramid, one group each: "
                    f"{self.dataset.values.lower()}.",
                }
            },
            "links": [
                *base["links"],
                {
                    "rel": "root",
                    "href": "./collection.json",
                    "type": "application/json",
                },
                *(
                    {
                        "rel": "item",
                        "href": f"./items/{it['id']}.json",
                        "type": "application/geo+json",
                    }
                    for it in items
                ),
            ],
        }

    def _build_item(
        self, level: LevelInfo, summary: StoreSummary, created: str
    ) -> JSON:
        """Build one HEALPix level's Item.

        Args:
            level (LevelInfo): The level and what its group holds.
            summary (StoreSummary): What the repository holds.
            created (str): When the Item was created (ISO 8601, UTC).

        Returns:
            JSON: The Item.
        """
        dimensions, variables = self._cube(level, summary)
        props: JSON = {
            "datetime": None,
            "start_datetime": _utc_to_iso(summary.times[0]),
            "end_datetime": _utc_to_iso(summary.times[-1]),
            "created": created,
            "title": f"{self.dataset.title} level {level.level}",
            "version": self.release,
            # The level's grid, as the store's own CF grid mapping describes it.
            # Nothing else: the variables are in "cube:variables", the Nside is
            # 2**level, and what the dataset is stays on the Collection.
            "healpix:level": level.level,
            "healpix:order": summary.order,
            # Not the level's 12 * 4**level cells: a regional source holds only
            # those its domain touches, and the cell extent gives the ID range.
            "healpix:n_cells": level.n_cells,
            "cube:dimensions": dimensions,
            "cube:variables": variables,
        }
        data: JSON = {
            **_icechunk_repo_as_asset(
                self.storage, self.release, self.snapshot, group=level.group
            ),
            "description": f"{self.dataset.values} on HEALPix level {level.level}: the "
            f"repository's '{level.group}' group, {level.n_cells} cells.",
        }
        geometry = _bbox_polygon(summary.bbox)
        collection = {"href": "../collection.json", "type": "application/json"}
        return {
            "type": "Feature",
            "stac_version": STAC_VERSION,
            "stac_extensions": [VERSION_EXT, DATACUBE_EXT],
            "id": self._item_id(level.level),
            "collection": self.cid,
            "geometry": geometry,
            "bbox": summary.bbox,
            "properties": props,
            "assets": {"data": data},
            "links": [
                {"rel": "collection", **collection},
                {"rel": "parent", **collection},
                {"rel": "root", **collection},
            ],
        }

    def _item_id(self, level: int) -> str:
        """Specify one level's Item ID.

        Args:
            level (int): The HEALPix level.

        Returns:
            str: The Item's ID, e.g. "barra2_c2-pt20m-level_11". The release is left
                out: it is already the Collection's, and an Item's ID only has to be
                unique within it.
        """
        return f"{self.dataset.name}-{self.tres_iso.lower()}-level_{level}"

    def _cube(self, level: LevelInfo, summary: StoreSummary) -> tuple[JSON, JSON]:
        """Describe one level's datacube: its dimensions and its variables.

        Args:
            level (LevelInfo): The level, for its cells and the variables it holds.
            summary (StoreSummary): What the repository holds.

        Returns:
            tuple[JSON, JSON]: The datacube extension's "cube:dimensions" and
                "cube:variables", in the store's dimension order (time, vertical, cell).
        """
        held = [v for v in summary.variables if v.name in level.variables]
        dimensions: JSON = {
            "time": {
                "type": "temporal",
                "description": "Start of the time step (UTC).",
                "extent": [
                    _utc_to_iso(summary.times[0]),
                    _utc_to_iso(summary.times[-1]),
                ],
                "step": self.tres_iso,  # the datacube's name for it
            }
        }
        for dim in summary.vertical:  # only those a variable of this level has
            if any(dim.name in v.dimensions for v in held):
                dimensions[dim.name] = {
                    "type": "spatial",
                    "axis": "z",
                    "values": dim.values,
                    "description": dim.description,
                    # left out where the source named none, rather than empty
                    **({"unit": dim.unit} if dim.unit else {}),
                }
        dimensions["cell"] = {
            "type": "cell",
            "description": f"HEALPix cell ID, {summary.order} ordering, level "
            f"{level.level}; {level.n_cells} of the level's {12 * 4**level.level} "
            "cells are covered.",
            "extent": level.cell_extent,
        }
        variables = {
            v.name: {
                "type": "data",
                "dimensions": v.dimensions,
                "description": v.description,
                **({"unit": v.unit} if v.unit else {}),
            }
            for v in held
        }
        return dimensions, variables


# ------------------------------------------------------------------
# CHECKING, WRITING, PUBLISHING
# ------------------------------------------------------------------
def validate(collection: JSON, items: list[JSON]) -> None:
    """Validate the Collection and every Item against STAC and each extension they use.

    Uses pystac's validation, which fetches the official schemas (once per run).

    Args:
        collection (JSON): The Collection.
        items (list[JSON]): Its Items.

    Raises:
        ValueError: If any of them is invalid, naming it and the reason.
    """
    for obj in [collection, *items]:
        try:
            validate_dict(obj)
        except STACValidationError as e:
            schema, reason, *_ = [*str(e).splitlines(), ""]
            raise ValueError(
                f"STAC {obj['type']} '{obj['id']}' is invalid: {reason} ({schema})"
            ) from e


def write_stac(out_dir: Path, collection: JSON, items: list[JSON]) -> Path:
    """Write the Collection and its Items as a static catalog (one JSON file each).

    Their relative links (root, item, collection, parent) point between these files.

    Args:
        out_dir (Path): The directory to write the Collection's folder into.
        collection (JSON): The Collection.
        items (list[JSON]): Its Items.

    Returns:
        Path: The Collection's folder, holding collection.json and items/<id>.json.
    """
    folder = Path(out_dir, collection["id"])
    Path(folder, "items").mkdir(parents=True, exist_ok=True)
    Path(folder, "collection.json").write_text(json.dumps(collection, indent=2))
    for item in items:
        Path(folder, "items", f"{item['id']}.json").write_text(json.dumps(item))
    logger.info(f"Wrote STAC Collection and {len(items)} Items to {folder}")
    return folder


def drop_stac(inbox: Path, collection: JSON, items: list[JSON]) -> Path:
    """Hand the Collection and its Items over through a folder the platform watches.

    They are written beside the folder, under `.incoming`, then moved in at once, so
    the platform never picks up a half-written release; one already waiting is replaced.

    Args:
        inbox (Path): The watched folder, e.g. on the LSDF.
        collection (JSON): The Collection.
        items (list[JSON]): Its Items.

    Returns:
        Path: The release's folder in the inbox.
    """
    staging = Path(inbox, ".incoming", collection["id"])
    shutil.rmtree(staging, ignore_errors=True)  # leftovers of an interrupted run
    write_stac(staging.parent, collection, items)
    target = Path(inbox, collection["id"])
    shutil.rmtree(target, ignore_errors=True)  # not yet picked up: replace it
    staging.rename(target)
    # The staging folder was this release's own, the directory holding it is shared:
    # rmdir takes it only once nothing else is staged there.
    with suppress(OSError):
        staging.parent.rmdir()
    logger.info(f"Handed Collection '{collection['id']}' over in {target}")
    return target


def publish_stac(api_url: str, collection: JSON, items: list[JSON]) -> None:
    """Create or replace the Collection and its Items in a STAC API (Transactions).

    The static catalog's relative links are left out: the API links its records itself.

    Args:
        api_url (str): The STAC API's root URL.
        collection (JSON): The Collection.
        items (list[JSON]): Its Items.

    Raises:
        requests.HTTPError: If the API refuses the Collection or an Item.
    """
    http = requests.Session()
    root = api_url.rstrip("/")
    targets = [(f"{root}/collections", collection)] + [
        (f"{root}/collections/{collection['id']}/items", item) for item in items
    ]
    for url, obj in targets:
        # only absolute links (e.g. the license's): the API links its records itself
        body = {**obj, "links": [ln for ln in obj["links"] if "://" in ln["href"]]}
        r = http.post(url, json=body, timeout=60)
        if r.status_code == 409:  # it exists already: replace it
            r = http.put(f"{url}/{body['id']}", json=body, timeout=60)
        if not r.ok:
            raise requests.HTTPError(
                f"STAC API refused '{body['id']}' ({r.status_code}): {r.text[:300]}",
                response=r,
            )
    logger.info(
        f"Published Collection '{collection['id']}' with {len(items)} Items to {root}"
    )


# ------------------------------------------------------------------
# HELPERS
# ------------------------------------------------------------------
def bbox_from_coords(latitude: np.ndarray, longitude: np.ndarray) -> list[float]:
    """Give the bounding box a set of points covers, as STAC wants it.

    For a regional source, whose store holds one latitude and longitude per covered
    HEALPix cell. A global source covers `WORLD_BBOX`.

    The box spans the shortest arc of longitude holding every point, the complement of
    the widest gap between them, so a domain either side of the prime meridian (ICON-EU)
    stays narrow. The points are cell centres, so the box falls inside by half a cell.

    Args:
        latitude (np.ndarray): The points' latitudes, in degrees.
        longitude (np.ndarray): Their longitudes, in degrees, in any convention.

    Returns:
        list[float]: West, south, east, north. West is greater than east where the box
            crosses the antimeridian, as GeoJSON has it (RFC 7946).

    Raises:
        ValueError: If no point is given.
    """
    lat = np.asarray(latitude, dtype=float).ravel()
    if not lat.size:
        raise ValueError("A bounding box needs at least one point.")
    lon = np.asarray(longitude, dtype=float).ravel()
    lon = ((lon + 180.0) % 360.0) - 180.0  # whatever the source's convention was

    ring = np.unique(lon)  # sorted, so consecutive entries bound the gaps
    gaps = np.diff(np.append(ring, ring[0] + 360.0))
    widest = int(np.argmax(gaps))
    west, east = float(ring[(widest + 1) % ring.size]), float(ring[widest])
    return [west, float(lat.min()), east, float(lat.max())]


def _collection_id(name: str, tres_iso: str, release: str) -> str:
    """Specify a dataset's Collection ID based on the temporal resolution and release.

    Args:
        name (str): The dataset's short name: a system operator, e.g. "cen", or a
            weather model, e.g. "barra2_r2" (both are `DatasetInfo.name`).
        tres_iso (str): The resolution as an ISO 8601 duration, e.g. "PT1H".
        release (str): The release, e.g. "v0.1.0".

    Returns:
        str: The release collection ID, e.g. "cen-pt1h__v0.1.0".
    """
    return f"{name}-{tres_iso.lower()}__{release}"


def _icechunk_repo_as_asset(
    storage: StorageInfo, release: str, snapshot: str, group: str | None = None
) -> JSON:
    """Describe the release's Icechunk repository as a STAC asset.

    Args:
        storage (StorageInfo): Where the repository lives.
        release (str): The release (its tag).
        snapshot (str): The tag's snapshot ID.
        group (str | None, optional): The group the Item's data sits in, for a
            repository holding more than one (a HEALPix pyramid's "level_8"). Defaults
            to None, the repository's root.

    Returns:
        JSON: The asset's fields, without a description.
    """
    asset = {
        "href": storage.href,  # the permanent data URL, never the storage itself
        "type": "application/vnd.icechunk",
        "title": f"Icechunk repository @ {release}",
        "roles": ["data"],
        "icechunk:repository": storage.prefix,
        "icechunk:tag": release,
        "icechunk:snapshot": snapshot,
    }
    return asset if group is None else {**asset, "icechunk:group": group}


def _bbox_polygon(bbox: list[float]) -> JSON:
    """Give a bounding box as the GeoJSON geometry an Item's `geometry` needs.

    A box whose east edge lies west of its west edge crosses the antimeridian, as
    BARRA2 R2's domain does (88 to 207 degrees east). RFC 7946 wants such a box cut at
    the antimeridian, into one polygon per side.

    Args:
        bbox (list[float]): West, south, east, north.

    Returns:
        JSON: The box as a Polygon, or as a MultiPolygon of the two halves if it
            crosses the antimeridian. Every ring is counter-clockwise (RFC 7946).
    """
    west, south, east, north = bbox
    if west <= east:
        return {"type": "Polygon", "coordinates": [_ring(west, south, east, north)]}
    return {
        "type": "MultiPolygon",
        "coordinates": [
            [_ring(west, south, 180.0, north)],
            [_ring(-180.0, south, east, north)],
        ],
    }


def _ring(west: float, south: float, east: float, north: float) -> list[list[float]]:
    """Give one box's exterior ring, counter-clockwise and closed (RFC 7946).

    Args:
        west (float): Western edge.
        south (float): Southern edge.
        east (float): Eastern edge.
        north (float): Northern edge.

    Returns:
        list[list[float]]: The ring's five positions, the first repeated as the last.
    """
    return [
        [west, south],
        [east, south],
        [east, north],
        [west, north],
        [west, south],
    ]


def _utc_to_iso(ts: pd.Timestamp) -> str:
    """Write a UTC timestamp as STAC wants it, e.g. '2024-01-01T03:00:00Z'.

    Args:
        ts (pd.Timestamp): The timestamp (tz-aware, or naive UTC).

    Returns:
        str: The ISO 8601 text with a 'Z'.
    """
    utc = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
    return utc.strftime("%Y-%m-%dT%H:%M:%SZ")
