"""AESO GENERATION UNIT REGISTRY.

AESO's "Existing Generation" map layer (s. its Connection Project Map): one point per
generating unit, with the asset it reports under ('Asset_ID' = the CSVs' 'Asset Short Name').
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
from rbc.utils.errors import DataStructureError
from rbc.utils.io import load_df_from_file

# ArcGIS feature layer behind the "Existing Generation" layer of AESO's Connection Project Map
URL_REGISTRY = (
    "https://services5.arcgis.com/6czaFAhUmpKiwuMe/arcgis/rest/services/"
    "Generation_Units_External/FeatureServer/4/query"
)

# Map: the layer's fields → the registry's columns
REGISTRY_FIELDS = {
    "Asset_ID": "asset_id",
    "Asset_Name": "asset_name",
    "Asset_Type": "asset_type",
    "Pool_Parti": "pool_participant",
    "Planning_A": "planning_area",
}

# Bounding box of AESO's grid (Alberta, and BC's Fort Nelson), to drop broken points
AESO_LAT = (48.9, 60.1)
AESO_LON = (-125.0, -109.9)


class AesoCoordinateRegistry:
    """AESO generation unit registry: each asset's point, name and pool participant.

    Only assets connected today are listed, so retired ones (e.g. Sundance #1-5) are
    left to coordinate finding.

    Attributes:
        cache_dir (Path): Path to the cache directory.
        df_units (pd.DataFrame): The layer's units, one row per point (s. `fetch_units`).
        df_registry (pd.DataFrame): One row per asset (s. `_combine_by_asset`).
    """

    def __init__(self, cache_dir: Path) -> None:
        """Initialize the AESO EGE registry for coordinate finding during processing.

        Loads the registry from cache ('generation_units_<year>.csv') if present,
        otherwise downloads it fresh. The cache holds the website's/map's fields as delivered.
        Coordinates are already provided in WGS84 (lat/lon), so no conversion required.

        Args:
            cache_dir (Path): Path to the cache directory.
        """
        self.cache_dir = Path(cache_dir)

        year = date.today().year
        cache_path = Path(self.cache_dir, f"generation_units_{year}.csv")
        if cache_path.is_file():
            logger.info(f"Loading AESO EGE registry from cache: {cache_path}")
            self.df_units = load_df_from_file(cache_path)
        else:
            self.df_units = self.fetch_units()
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.df_units.to_csv(cache_path, index=False)
            logger.info(f"Cached AESO EGE registry to: {cache_path}")

        self.df_registry = self._combine_by_asset(self.df_units)

    @staticmethod
    def fetch_units() -> pd.DataFrame:
        """Download the layer's units, page by page.

        Returns:
            pd.DataFrame: One row per unit with the columns of REGISTRY_FIELDS, "lat" and
                "lon" (WGS84).

        Raises:
            requests.RequestException: If a request still fails after all retries.
            DataStructureError: If the response structure changed.
        """
        params: dict[str, str | int] = {
            "where": "1=1",
            "outFields": ",".join(REGISTRY_FIELDS),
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
                response = requests.get(URL_REGISTRY, params=params, timeout=60)
                response.raise_for_status()
                body = response.json()
            except (requests.RequestException, ValueError) as e:
                if attempt >= MAX_RETRIES:
                    raise
                attempt += 1
                logger.warning(f"Registry request failed ({type(e).__name__}), retry")
                time.sleep(5)
                continue

            if "error" in body or "features" not in body:
                raise DataStructureError(
                    f"AESO registry structure changed: {body.get('error', body)}"
                )
            try:
                for feature in body["features"]:
                    point = feature.get("geometry") or {}
                    rows.append(
                        {
                            **{
                                col: feature["attributes"][field]
                                for field, col in REGISTRY_FIELDS.items()
                            },
                            "lat": point.get("y"),
                            "lon": point.get("x"),
                        }
                    )
            except KeyError as e:
                raise DataStructureError(f"AESO registry is missing field {e}") from e

            if not body.get("exceededTransferLimit"):
                break
            params["resultOffset"] = len(rows)

        return pd.DataFrame(rows, columns=[*REGISTRY_FIELDS.values(), "lat", "lon"])

    @staticmethod
    def _combine_by_asset(df_units: pd.DataFrame) -> pd.DataFrame:
        """Combine the units into one row per asset, with their mean point and sites.

        An asset whose units lie more than MAX_SITE_KM apart (e.g. 'BOW1', TransAlta's
        Bow River hydro plants) also gets a MultiPoint of its sites. Its mean point is no
        site, only the sign for coordinate finding that the registry located it (STAC
        takes the MultiPoint).

        Args:
            df_units (pd.DataFrame): The registry's units (s. `fetch_units`).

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
                f"{int(outside.sum())} AESO registry points outside AESO's grid dropped: "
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

        df_registry = pd.DataFrame(rows)
        several = df_registry.loc[df_registry["geometry"].notna(), "id"].tolist()
        logger.info(
            f"Loaded {len(df_registry)} assets from AESO registry, "
            f"{int(df_registry['lat'].notna().sum())} with a point "
            f"({len(several)} on several sites: {several})."
        )
        return df_registry
