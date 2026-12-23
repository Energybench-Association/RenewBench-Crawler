"""AESO LOCATOR.

The official locator of AESO's EGEs, built from the location data of AESO's "Existing
Generation" map layer (s. its Connection Project Map). The layer has one point per
generating unit, with the EGE it reports under ('Asset_ID' = the CSVs' 'Asset Short Name').
"""

import time
from datetime import date
from itertools import combinations
from pathlib import Path

import numpy as np
import pandas as pd
import requests
from loguru import logger
from shapely.geometry import MultiPoint

from rbc.energy.utils.downloading import MAX_RETRIES
from rbc.energy.utils.spatial import MAX_SITE_KM, get_distance_km
from rbc.publish.providers import Provider
from rbc.utils.errors import DataStructureError
from rbc.utils.io import load_df_from_file

# The location data's provider: AESO's Connection Project Map
LOCATION_PROVIDER = Provider(
    name="Alberta Electric System Operator (AESO): Connection Project Map",
    url="https://experience.arcgis.com/experience/e424ce9b6f2a4b0c99a7e152a0554090",
    use="Location",
)

# ArcGIS feature layer behind the "Existing Generation" layer of AESO's Connection Project Map
LOCATION_DATA_URL = (
    "https://services5.arcgis.com/6czaFAhUmpKiwuMe/arcgis/rest/services/"
    "Generation_Units_External/FeatureServer/4/query"
)

# Map: the map layer's fields → the location data's columns
LOCATION_DATA_FIELDS = {
    "Asset_ID": "asset_id",
    "Asset_Name": "asset_name",
    "Asset_Type": "asset_type",
    "Pool_Parti": "pool_participant",
    "Planning_A": "planning_area",
}

# Bounding box of AESO's grid (Alberta, and BC's Fort Nelson), to drop broken points
AESO_LAT = (48.9, 60.1)
AESO_LON = (-125.0, -109.9)


class AesoLocator:
    """Official locator of AESO's EGEs, built from the map layer's location data.

    Downloads each unit's point, name and operator from the map layer.
    The layer only lists EGEs connected today, so retired ones (e.g. Sundance #1-5) are
    left to the coordinate finding pipeline.

    Attributes:
        cache_dir (Path): Path to the cache directory.
        df_units (pd.DataFrame): The map layer's units (s. `fetch_location_data`).
        df (pd.DataFrame): AESO's location data with lat/lon, one row per EGE ID
            (s. `_combine_by_asset`).
    """

    def __init__(self, cache_dir: Path) -> None:
        """Initialize the locator from AESO's location data.

        Loads the location data from cache ('generation_units_<year>.csv') if present,
        otherwise downloads it fresh. The cache holds the map layer's fields as
        delivered. Coordinates are provided in WGS84 (lat/lon), so no conversion is required.

        Args:
            cache_dir (Path): Path to the cache directory.
        """
        self.cache_dir = Path(cache_dir)

        year = date.today().year
        cache_path = Path(self.cache_dir, f"generation_units_{year}.csv")
        if cache_path.is_file():
            logger.info(f"Loading AESO location data from cache: {cache_path}")
            self.df_units = load_df_from_file(cache_path)
        else:
            self.df_units = self.fetch_location_data()
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.df_units.to_csv(cache_path, index=False)
            logger.info(f"Cached AESO location data to: {cache_path}")

        self.df = self._combine_by_asset(self.df_units)

    @staticmethod
    def fetch_location_data() -> pd.DataFrame:
        """Download the map layer's units as location data, page by page.

        Returns:
            pd.DataFrame: One row per unit with the LOCATION_DATA_FIELDS names as columns,
                plus "lat" and "lon" (in WGS84).

        Raises:
            requests.RequestException: If a request still fails after all retries.
            DataStructureError: If the response structure changed.
        """
        params: dict[str, str | int] = {
            "where": "1=1",
            "outFields": ",".join(LOCATION_DATA_FIELDS),
            "returnGeometry": "true",
            "outSR": 4326,
            "orderByFields": "FID",
            "resultOffset": 0,
            "f": "json",
        }
        rows: list[dict] = []
        attempt = 0
        while True:
            try:
                response = requests.get(LOCATION_DATA_URL, params=params, timeout=60)
                response.raise_for_status()
                body = response.json()
            except (requests.RequestException, ValueError) as e:
                if attempt >= MAX_RETRIES:
                    raise
                attempt += 1
                logger.warning(
                    f"AESO location data request failed ({type(e).__name__}), retry"
                )
                time.sleep(5)
                continue

            if "error" in body or "features" not in body:
                raise DataStructureError(
                    f"AESO location data structure changed: {body.get('error', body)}"
                )
            try:
                for feature in body["features"]:
                    point = feature.get("geometry") or {}
                    rows.append(
                        {
                            **{
                                col: feature["attributes"][field]
                                for field, col in LOCATION_DATA_FIELDS.items()
                            },
                            "lat": point.get("y"),
                            "lon": point.get("x"),
                        }
                    )
            except KeyError as e:
                raise DataStructureError(
                    f"AESO location data is missing field {e}"
                ) from e

            if not body.get("exceededTransferLimit"):
                break
            params["resultOffset"] = len(rows)

        return pd.DataFrame(
            rows, columns=[*LOCATION_DATA_FIELDS.values(), "lat", "lon"]
        )

    @staticmethod
    def _combine_by_asset(df_units: pd.DataFrame) -> pd.DataFrame:
        """Combine the units into one row per EGE, with their mean location point and sites.

        An EGE whose units lie more than MAX_SITE_KM apart (e.g. 'BOW1', TransAlta's
        Bow River hydro plants) also gets a MultiPoint of its sites. Its mean point is no
        site, only the sign for coordinate finding that the location data has it (STAC
        takes the MultiPoint).

        Args:
            df_units (pd.DataFrame): The map layer's units (s. `fetch_location_data`).

        Returns:
            pd.DataFrame: One row per asset with "id" (the asset ID), "name", "operator"
                (the pool participant), "lat", "lon" (the mean point) and "geometry"
                (the MultiPoint, only for an asset on several sites).
        """
        df = df_units.assign(
            asset_id=df_units["asset_id"].astype("string").str.strip(),
            lat=pd.to_numeric(df_units["lat"], errors="coerce"),
            lon=pd.to_numeric(df_units["lon"], errors="coerce"),
        )
        in_area = df["lat"].between(*AESO_LAT) & df["lon"].between(*AESO_LON)
        if (outside := df["lat"].notna() & ~in_area).any():
            logger.warning(
                f"{int(outside.sum())} AESO location data points outside AESO's grid dropped: "
                f"{sorted(df.loc[outside, 'asset_id'].unique())}"
            )
        df.loc[~in_area, ["lat", "lon"]] = np.nan
        df = df[df["asset_id"].notna() & (df["asset_id"] != "")]

        rows = []
        for asset_id, units in df.groupby("asset_id", sort=True):
            points = units[["lat", "lon"]].dropna().drop_duplicates()
            spread = max(
                (
                    get_distance_km(a, b) or 0.0
                    for a, b in combinations(points.to_numpy(), 2)
                ),
                default=0.0,
            )
            one_site = spread <= MAX_SITE_KM
            sites = MultiPoint(points[["lon", "lat"]].to_numpy())  # x, y = lon, lat
            operators = units["pool_participant"].dropna().unique()
            rows.append(
                {
                    "id": asset_id,
                    "name": units["asset_name"].iloc[0],
                    "operator": operators[0] if len(operators) == 1 else None,
                    "lat": points["lat"].mean(),
                    "lon": points["lon"].mean(),
                    "geometry": None if one_site else sites,
                }
            )

        df_assets = pd.DataFrame(rows)
        several = df_assets.loc[df_assets["geometry"].notna(), "id"].tolist()
        logger.info(
            f"Loaded {len(df_assets)} EGEs ('assets') from AESO location data, "
            f"{int(df_assets['lat'].notna().sum())} with a point "
            f"({len(several)} on several sites: {several})."
        )
        return df_assets
