"""CEN LOCATOR.

The official locator of CEN's EGEs, built from the location data of CEN's `centrales`
API endpoint.
"""

import re
import time
from datetime import date
from pathlib import Path

import pandas as pd
import requests
from loguru import logger
from pyproj import Transformer

from rbc.energy.cen.downloader import URL_ROOT
from rbc.energy.utils.downloading import MAX_RETRIES
from rbc.publish.providers import Provider
from rbc.utils.errors import DataStructureError
from rbc.utils.io import load_df_from_file

# The location data's provider: CEN's public information system (SIP), here its docs
LOCATION_PROVIDER = Provider(
    name="Coordinador Eléctrico Nacional (CEN): SIP API, 'centrales' endpoint",
    url="https://portal.api.coordinador.cl/documentacion?service=sipubv2#:~:text=%2Fcentrales,centrales",
    use="Location",
)

# CEN's `centrales` API endpoint (returns all EGEs incl. retired regardless of requested date)
LOCATION_DATA_URL = f"{URL_ROOT}centrales/v4/findByDate"

# Chilean territory bounding box (incl. islands) to drop any broken coordinates
CHILE_LAT = (-56.5, -17.0)
CHILE_LON = (-110.0, -66.0)


class CenLocator:
    """Official locator of CEN's EGEs, built from the `centrales` endpoint's location data.

    Downloads the location data (unique EGE infos and their UTM coordinates) and converts
    the coordinates to lat/lon. The data also contains retired EGEs, so it covers older
    generation data as well.

    Attributes:
        token (str): The CEN API token.
        cache_dir (Path): Path to the cache directory.
        year (int): The current year.
        df (pd.DataFrame): CEN's location data with lat/lon, one row per EGE ID.
    """

    def __init__(self, token: str, cache_dir: Path):
        """Initialize the locator from CEN's location data.

        Loads the location data from cache ('centrales_<year>.csv' in cache_dir) if present,
        otherwise downloads it fresh. The cache holds the API's fields as delivered, so
        lat/lon are converted from its UTM fields on every load.

        Args:
            token (str): The CEN API token.
            cache_dir (Path): Path to the cache directory for the location data.
        """
        self.token = token
        self.cache_dir = Path(cache_dir)

        self.year = date.today().year
        cache_path = Path(self.cache_dir, f"centrales_{self.year}.csv")
        if cache_path.is_file():
            logger.info(f"Loading CEN location data from cache: {cache_path}")
            # UTM fields as text: their separators decide the value ('300.000' is 300 km)
            utm_as_text = {
                c: str for c in ("coordenada_este", "coordenada_norte", "zona_huso")
            }
            df = load_df_from_file(cache_path, dtype=utm_as_text)
        else:
            df = self.fetch_location_data()
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            df.to_csv(cache_path, index=False)
            logger.info(f"Cached CEN location data to: {cache_path}")

        self.df = self._add_latlon(df)

    def fetch_location_data(self) -> pd.DataFrame:
        """Download CEN's location data, keeping the API's fields as delivered.

        Returns:
            pd.DataFrame: One row per EGE with the API's own field names as columns:
                ['id_central', 'central', 'tipo_tecnologia', 'estado', 'comuna', 'region',
                'coordenada_este', 'coordenada_norte', 'zona_huso'].

        Raises:
            requests.RequestException: If a request still fails after all retries.
            DataStructureError: If the response structure changed.
        """
        day = f"{self.year}-01-01"  # required, but has no effect on the result
        params: dict[str, str | int] = {
            "startDate": day,
            "endDate": day,
            "user_key": self.token,
            "limit": 1500,  # as of 2026, 1362 EGEs are parsed and this works in one go
            "page": 1,
        }

        rows: list[dict] = []
        attempt = 0
        while True:
            try:
                response = requests.get(LOCATION_DATA_URL, params=params, timeout=120)
                response.raise_for_status()
            except requests.RequestException as e:
                if attempt >= MAX_RETRIES:
                    raise
                attempt += 1
                logger.warning(
                    f"CEN location data request failed ({type(e).__name__}), retry"
                )
                time.sleep(5)
                continue

            try:
                body = response.json()
                rows.extend(body["data"])
                if int(params["page"]) >= body["totalPages"]:
                    break
            except (ValueError, KeyError) as e:
                raise DataStructureError(
                    f"CEN location data structure changed: {type(e).__name__} {e}"
                ) from e
            params["page"] = int(params["page"]) + 1

        try:
            df = pd.DataFrame(
                {
                    "id_central": [int(r["id_central"]) for r in rows],
                    "central": [str(r["central"]) for r in rows],
                    "tipo_tecnologia": [r.get("tipo_tecnologia") for r in rows],
                    "estado": [r.get("estado") or None for r in rows],
                    "comuna": [r.get("comuna") for r in rows],
                    "region": [r.get("region") for r in rows],
                    "coordenada_este": [r.get("coordenada_este") for r in rows],
                    "coordenada_norte": [r.get("coordenada_norte") for r in rows],
                    "zona_huso": [r.get("zona_huso") for r in rows],
                }
            )
        except KeyError as e:
            raise DataStructureError(f"CEN location data is missing column {e}") from e

        return df.drop_duplicates("id_central").reset_index(drop=True)

    @staticmethod
    def _add_latlon(df: pd.DataFrame) -> pd.DataFrame:
        """Add lat/lon (WGS84) columns, converted from the location data's UTM fields.

        Args:
            df (pd.DataFrame): Location data rows with the API's UTM fields, as text.

        Returns:
            pd.DataFrame: The rows with 'lat' and 'lon' added (empty where not convertible).
        """
        latlon = [
            utm_to_latlon(east, north, zone)
            for east, north, zone in zip(
                df["coordenada_este"], df["coordenada_norte"], df["zona_huso"]
            )
        ]
        df = df.assign(lat=[lat for lat, _ in latlon], lon=[lon for _, lon in latlon])

        logger.info(
            f"Loaded {len(df)} EGEs from CEN location data, "
            f"{int(df['lat'].notna().sum())} with valid coordinates."
        )
        return df


def utm_to_latlon(easting, northing, zone) -> tuple[float | None, float | None]:
    """Convert UTM coordinates as reported by CEN to lat/lon (WGS84).

    Uses the EGEs's own UTM zone (Chilean EGEs lie in zones 18 and 19) and handles
    CEN's number formats, e.g. '679310,49', '6.287.533,3', '300.000', '5762380.85'.

    Args:
        easting (str | None): Easting in meters ('coordenada_este').
        northing (str | None): Northing in meters ('coordenada_norte').
        zone (str | None): UTM zone, e.g. '18G', '19 H' ('zona_huso').

    Returns:
        tuple[float | None, float | None]: (lat, lon), or (None, None) if values are
            missing, unparsable or the point lies outside Chile.
    """
    try:
        numbers = []
        for text in (easting, northing):
            t = str(text).replace(" ", "")

            # '.' = thousands separator if a decimal comma is present ('6.287.533,3')
            # or if it groups digits in threes ('300.000'), else decimal ('5762380.85')
            if "," in t or re.fullmatch(r"\d{1,3}(\.\d{3})+", t):
                t = t.replace(".", "")
            numbers.append(float(t.replace(",", ".")))
    except ValueError:
        return None, None

    zone_match = re.search(r"\d{1,2}", str(zone))
    if zone_match is None or not 1 <= (zone_number := int(zone_match.group())) <= 60:
        return None, None

    utm_crs = f"EPSG:327{zone_number:02d}"  # UTM zones in the southern hemisphere
    lon, lat = Transformer.from_crs(utm_crs, "EPSG:4326", always_xy=True).transform(
        numbers[0], numbers[1]
    )
    if CHILE_LAT[0] <= lat <= CHILE_LAT[1] and CHILE_LON[0] <= lon <= CHILE_LON[1]:
        return float(lat), float(lon)
    return None, None


if __name__ == "__main__":
    cen_loc = CenLocator(token="<cen_token>", cache_dir=Path("my/path/cen/coordinates"))
