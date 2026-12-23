"""Region checking.

Verifies that a matched coordinate lies inside the region the operator declares for its
EGE (e.g. ONS' `nom_estado`), backed by Natural Earth's admin-1 (states/provinces) data.
Used as a veto in name matching (see ``matcher._compare_region``) and as a final check
on all matched EGEs (see ``BasePipeline._step_validate_region``).
"""

import re
from pathlib import Path
from typing import NamedTuple

import geopandas as gpd
from loguru import logger
from shapely.geometry import Point
from shapely.geometry.base import BaseGeometry
from shapely.prepared import PreparedGeometry, prep

from rbc.coordinates.utils.resources import fetch_resource
from rbc.coordinates.utils.values import normalize_name, strip_str

# Natural Earth admin-1 (states/provinces): public domain, ~4600 regions worldwide.
NE_URL = "https://naciscdn.org/naturalearth/10m/cultural/"
NE_ADMIN1_FILE = "ne_10m_admin_1_states_provinces.zip"
NE_ADMIN1_ZIP_URL = NE_URL + NE_ADMIN1_FILE
# Pattern: an ISO 3166-2 code (NE marks its stand-ins with "~", e.g. "-99-X16~", "XK-X01~")
ISO_3166_2_PATTERN = re.compile(r"^[A-Z]{2}-[A-Z0-9]{1,3}$")
# Tolerance for boundary imprecision (e.g. offshore wind, hydro plants on border rivers)
BUFFER_KM = 20.0

# Map: region name a sysop uses → region name Natural Earth uses
REGION_ALIASES: dict[str, str] = {
    "Metropolitana de Santiago": "Región Metropolitana de Santiago",  # CL (CEN registry)
    "Magallanes y de la Antártica Chilena": "Región de Magallanes y de la Antártica Chilena",
}


class _Region(NamedTuple):
    """A region's polygons (exact, buffered by BUFFER_KM) and ISO 3166-2 code."""

    exact: PreparedGeometry
    buffered: PreparedGeometry
    code: str | None  # e.g. "CA-AB"


class RegionRegistry:
    """Admin-1 region lookup, telling whether a coordinate lies in a named region.

    Built once per run and shared across a run's directories (see
    `build_shared_resources`), so the Natural Earth data is read once and every
    country's prepared polygons are reused. Nothing is read or downloaded until the
    first check that actually names a region, which most operators never do.

    Attributes:
        cache_dir (Path | None): Directory of the local admin-1 zip. If None, the
            data is read straight from `NE_ADMIN1_ZIP_URL`.
        update (bool): Whether to download a fresh copy of the admin-1 zip.
    """

    def __init__(self, cache_dir: Path | None = None, update: bool = False) -> None:
        """Initialize RegionRegistry (no data is read until the first region check).

        Args:
            cache_dir (Path | None, optional): Directory of the local admin-1 zip.
                Defaults to None, in which case the data is read from its URL.
            update (bool, optional): Download a fresh copy of the admin-1 zip, even
                if one exists locally. Defaults to False.
        """
        self.cache_dir = cache_dir
        self.update = update

        self.df_admin1: gpd.GeoDataFrame | None = None  # the whole admin-1 dataset
        # cache for each country's regions by name, built on first use
        self.cache_country_index: dict[str, dict[str, _Region]] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def classify_match(
        self, country: str, target_region: str | None, cand_coord: tuple[float, float]
    ) -> str:
        """Whether the candidate coordinate (lat, lon) lies within the target region.

        Args:
            country (str): The target's country.
            target_region (str | None): The target's region.
            cand_coord (tuple[float, float]): The candidate coordinate (lat, lon).

        Returns:
            str: Position of the candidate coordinate relative to the target region.
                ``"unknown"``        — no region given, or its name has no polygon.
                ``"within_borders"`` — inside the region.
                ``"within_bounds"``  — outside, but within BUFFER_KM of it.
                ``"mismatch"``       — clearly elsewhere.
        """
        region = normalize_name(target_region)
        if not region:
            return "unknown"  # no info

        found = self._get_country_regions(country).get(region)
        if found is None:
            return "unknown"  # unresolvable name must never veto

        point = Point(cand_coord[1], cand_coord[0])  # shapely is (x=lon, y=lat)
        if found.exact.contains(point):
            return "within_borders"
        if found.buffered.contains(point):
            return "within_bounds"

        return "mismatch"

    def geometry(
        self, country: str, region: str | None = None, generalize: float = 0.1
    ) -> BaseGeometry | None:
        """Give a region's outline, or the whole country's without a region.

        Used to place EGEs located only to their region or country (e.g. as STAC
        geometry).

        Args:
            country (str): The country.
            region (str | None, optional): The region's name, as the sysop gives it.
                Defaults to None, which gives the country's outline.
            generalize (float, optional): Buffer and simplification in degrees
                (0.1° ≈ 10 km). Defaults to 0.1; 0 gives the exact polygon.

        Returns:
            BaseGeometry | None: The (multi)polygon in lon/lat, None if unknown.
        """
        if region is None:
            gdf = self._get_admin1_df()
            gdf = gdf[gdf["admin"].map(normalize_name) == normalize_name(country)]
            if gdf.empty:
                return None
            geom = gdf.geometry.union_all()
        else:
            found = self._get_country_regions(country).get(normalize_name(region))
            if found is None:
                return None
            geom = found.exact.context
        return geom.buffer(generalize).simplify(generalize) if generalize else geom

    def iso_code(self, country: str, region: str) -> str | None:
        """Give a region's ISO 3166-2 code (e.g. "Alberta" -> "CA-AB").

        Args:
            country (str): The region's country.
            region (str): The region's name, as the sysop gives it.

        Returns:
            str | None: The ISO 3166-2 code, None if the region is unknown.
        """
        found = self._get_country_regions(country).get(normalize_name(region))
        return found.code if found is not None else None

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _get_country_regions(self, country: str) -> dict[str, _Region]:
        """Map normalized region names of a country to their polygons and ISO code.

        Calculated once per country for fast point-in-polygon checks. Defines an exact and
        buffered polygon, so `classify_match` can tell "inside" from "just over the border".

        Args:
            country (str): The country to map to.

        Returns:
            dict[str, _Region]: A dictionary mapping the region name to its region.
        """
        if country in self.cache_country_index:
            return self.cache_country_index[country]

        index: dict[str, _Region] = {}
        self.cache_country_index[country] = index

        # 1. filter to the country ("Amazonas" exists in BR, CO, PE and VE)
        gdf = self._get_admin1_df()
        gdf = gdf[gdf["admin"].map(normalize_name) == normalize_name(country)].copy()
        if gdf.empty:
            logger.warning(
                f"No admin-1 regions found for '{country}'. Region check disabled."
            )
            return index

        # 2. buffer in a metric CRS (tolerance in km, not °); then back to lat/lon
        centroid = gdf.geometry.union_all().centroid
        metric_crs = (
            f"+proj=ortho +lat_0={centroid.y} +lon_0={centroid.x} "
            f"+datum=WGS84 +units=m +no_defs"
        )
        gdf["buffered"] = (
            gdf.to_crs(metric_crs).buffer(BUFFER_KM * 1000).to_crs(gdf.crs)
        )

        for _, row in gdf.iterrows():
            code = strip_str(row.get("iso_3166_2")) or ""
            found = _Region(
                prep(row["geometry"]),
                prep(row["buffered"]),
                code if ISO_3166_2_PATTERN.match(code) else None,
            )

            for col in ("name", "name_en", "name_alt"):  # "name_alt" vals "|"-separated
                for alt in (strip_str(row.get(col)) or "").split("|"):
                    if name := normalize_name(alt):
                        index.setdefault(name, found)

        # 3. add the sysop's own names for regions (only where the region is this country's)
        for alias, ne_name in REGION_ALIASES.items():
            if (found_ne := index.get(normalize_name(ne_name))) is not None:
                index.setdefault(normalize_name(alias), found_ne)

        return index

    def _get_admin1_df(self) -> gpd.GeoDataFrame:
        """Get the Natural Earth admin-1 dataset, reading it only on the first call.

        Read from the local copy in `cache_dir` (downloaded on first use), or straight
        from the URL if no `cache_dir` was given.

        Returns:
            gpd.GeoDataFrame: The NE admin 1 geodataframe.
        """
        if self.df_admin1 is None:
            source: Path | str = NE_ADMIN1_ZIP_URL
            if self.cache_dir is not None:
                cache_path = Path(self.cache_dir, NE_ADMIN1_FILE)
                local = fetch_resource(NE_ADMIN1_ZIP_URL, cache_path, self.update)
                source = local if local is not None else NE_ADMIN1_ZIP_URL

            self.df_admin1 = gpd.read_file(source)

        return self.df_admin1
