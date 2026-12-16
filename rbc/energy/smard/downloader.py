"""SMARD DATA DOWNLOADER.

Access of SMARD's (Bundesnetzagentur) per-unit generation through the JSON files its
website's charts load (no documented API, s. https://github.com/bundesAPI/smard-api):
- the units: `power_plant_metadata.json` (plants, their blocks, coordinates, ...), names
  as keys of the website's German translations (`lang-de.json`), e.g. 'KW-Name.<code>'.
- the series: per unit ('productionId') and control area ('regionId') an index of weekly
  chunks (`index_hour.json`), each chunk the unit's hourly values in UTC (epoch ms).
"""

import time
from pathlib import Path

import pandas as pd
import requests
from loguru import logger

from rbc.energy.utils.downloading import DownloadTask, EnergyDownloader
from rbc.energy.utils.temporal import get_period_bounds
from rbc.utils.errors import DataStructureError, MissingDataError

URL_BASE = "https://www.smard.de/app"
METADATA_URL = f"{URL_BASE}/power_plant_data/power_plant_metadata.json"
TRANSLATIONS_URL = f"{URL_BASE}/assets/translations/lang-de.json"
CHART_URL = URL_BASE + "/chart_data/{pid}/{region}/"

TZ = "Europe/Berlin"  # SMARD's weekly chunks start on Mondays, 00:00 German time
MIN_YEAR = (
    2015  # first values: 2015-01-05 (the index starts 2014-12-29, without values)
)
# SMARD's original per-unit resolution. Its 'quarterhour' series of the same units are
# "calculated" (each hour split into 4 equal quarters, s. its CSV export), so not used.
RESOLUTION = "hour"
TEMPORAL_RESOLUTION = "1h"
CHUNK = pd.Timedelta(weeks=1)
# Months that ended less than this long ago aren't downloaded yet: SMARD publishes a
# unit's values days late (5 days seen), so their files would be incomplete for good.
PUBLICATION_LAG = pd.Timedelta(days=14)

# SMARD refuses connections for minutes when asked too fast (seen after ~1000 requests
# within a few minutes), so requests are sequential and spaced, and wait out a refusal.
REQUEST_INTERVAL = 1.0  # s between two requests
REFUSAL_WAIT = 60  # s to wait after a refused connection
MAX_REFUSALS = 5  # refusals in a row before the error is passed on (s. RETRY_ERRORS)
TIMEOUT = 60  # s

# Columns saved as raw: one row per unit block and hour (UTC start), s. data_sources.md
RAW_COLS = [
    "timestamp",
    "production_id",
    "block_code",
    "block_id",
    "block_name",
    "unit_name",
    "plant_code",
    "plant_name",
    "company",
    "region",
    "state",
    "country",
    "lat",
    "lon",
    "fuel",
    "capacity",
    "status",
    "commissioning",
    "chp",
    "value",
]


class SmardDownloader(EnergyDownloader):
    """SMARD data downloader.

    Downloads one CSV per local month (Europe/Berlin) with every unit's hourly values in
    it. The months are downloaded one after the other (s. REQUEST_INTERVAL), each week's
    chunk once (a chunk spanning two months is kept for the next one).

    Attributes:
        units (pd.DataFrame): One row per unit block that has a series (s. RAW_COLS).
        _session (requests.Session): The session all requests share.
        _last_request (float): When the last request was sent (s. `_get_json`).
        _indices (dict[tuple[int, str], list[int]]): Each unit's chunk starts (epoch
            ms), by its (production ID, region), loaded once per run.
        _chunks (dict[str, list]): The chunks the last month used, by URL.
    """

    def __init__(
        self,
        output_path: Path,
        years: list[int],
        resume: bool = True,
    ) -> None:
        """Initializes the instance and loads SMARD's units.

        Args:
            output_path (Path): Path to the output directory.
            years (list[int]): List of years to get data for.
            resume (bool, optional): Whether to resume from a previous download (True)
                or start from scratch (False). Defaults to True.

        Raises:
            ConnectionError: If SMARD's unit metadata isn't reachable.
        """
        super().__init__(
            output_path=output_path, years=years, start_year=MIN_YEAR, resume=resume
        )
        self._session = requests.Session()
        self._last_request = 0.0
        self._indices: dict[tuple[int, str], list[int]] = {}
        self._chunks: dict[str, list] = {}
        self._check_connection(
            lambda: self._session.head(METADATA_URL, timeout=TIMEOUT), "SMARD"
        )
        self.units = self._load_units()

        logger.info(
            f"SMARD Downloader initialized for:\n- years:\t\t{years}\n"
            f"- units:\t\t{self.units['production_id'].nunique()}"
        )

    def download_data(self) -> None:
        """Download every month of the given years that SMARD has published by now."""
        published_by = self.today.tz_localize(TZ) - PUBLICATION_LAG
        months = [
            m
            for m in self._get_month_list()
            if get_period_bounds(m, TZ)[1] <= published_by
        ]
        if not months:
            logger.warning(f"No month of {self.years} published yet: nothing to do.")
            return

        tasks = [
            DownloadTask(date=m, temporal_resolution=TEMPORAL_RESOLUTION)
            for m in months
        ]
        logger.info(
            f"Downloading tasks: {tasks[0].identifier} --- {tasks[-1].identifier}"
        )
        for task in tasks:  # one after the other, s. REQUEST_INTERVAL
            self._threading_wrapper(task)

    def _get_task_data(self, task: DownloadTask) -> pd.DataFrame:  # type: ignore[override]
        """Get all units' hourly values of one local month.

        Values SMARD reports as null (before a unit's first or after its last value, or
        not reported) are left out.

        Args:
            task (DownloadTask): The metadata of a downloading task, here: date (YYYY-MM)

        Returns:
            pd.DataFrame: One row per unit block and hour with a value (s. RAW_COLS).

        Raises:
            MissingDataError: If no unit has a value in the month.
            DataStructureError: If a chunk isn't SMARD's known structure.
        """
        start, end = get_period_bounds(task.date, TZ)
        start_ms, end_ms = (int(t.timestamp() * 1000) for t in (start, end))
        # a chunk spans 167-169 hours around DST changes: look a day further back
        reach_ms = int((CHUNK + pd.Timedelta(days=1)).total_seconds() * 1000)

        chunks: dict[str, list] = {}  # the ones used now, kept for the next month
        parts = []
        for (pid, region), blocks in self.units.groupby(
            ["production_id", "region"], sort=False
        ):
            weeks = [
                w
                for w in self._get_index(pid, region)
                if start_ms - reach_ms < w < end_ms
            ]
            points = []
            for week in weeks:
                url = f"{CHART_URL.format(pid=pid, region=region)}"
                url += f"{pid}_{region}_{RESOLUTION}_{week}.json"
                chunks[url] = self._chunks.get(url) or self._get_series(url)
                points += [p for p in chunks[url] if start_ms <= p[0] < end_ms]

            values = pd.DataFrame(points, columns=["ms", "value"]).dropna()
            if values.empty:
                continue
            values["timestamp"] = pd.to_datetime(values["ms"], unit="ms", utc=True)
            parts.append(blocks.merge(values[["timestamp", "value"]], how="cross"))

        self._chunks = chunks
        if not parts:
            raise MissingDataError("No unit has a value in this month.")

        df = pd.concat(parts, ignore_index=True)
        df["timestamp"] = df["timestamp"].map(lambda t: t.isoformat())
        return df.sort_values(["production_id", "block_code", "timestamp"])[RAW_COLS]

    # ------------------------------------------------------------------
    # HELPERS
    # ------------------------------------------------------------------
    def _load_units(self) -> pd.DataFrame:
        """Load SMARD's unit blocks that have a series, with their names in German.

        Returns:
            pd.DataFrame: One row per unit block (s. RAW_COLS, without time and value).

        Raises:
            DataStructureError: If the metadata isn't SMARD's known structure.
        """
        plants = self._get_json(METADATA_URL)
        names = self._get_json(TRANSLATIONS_URL)

        def name(key: object) -> object:
            """Resolve a translation key ('KW-Name.SEE912...'), else its last part."""
            if not isinstance(key, str):
                return key
            return names.get(key, key.split(".", 1)[-1])

        rows = []
        try:
            for plant in plants["plants"]:
                for block in plant["blocks"]:
                    if block["productionId"] is None:  # a block without a series
                        continue
                    lat, lon = plant["coordinates"] or (None, None)
                    rows.append(
                        {
                            "production_id": int(block["productionId"]),
                            "block_code": block["blockCode"],
                            "block_id": block["id"],
                            "block_name": name(block["name"]),
                            "unit_name": f"{name(plant['name'])} {name(block['name'])}",
                            "plant_code": plant["code"],
                            "plant_name": name(plant["name"]),
                            "company": plant["company"],
                            "region": plant["regionId"],
                            "state": name(plant["state"]),
                            "country": name(plant["country"]),
                            "lat": lat,
                            "lon": lon,
                            "fuel": name(block["resource"]),
                            "capacity": block["power"],
                            "status": name(block["status"]),
                            "commissioning": block["commissioning"],
                            "chp": name(block["chp"]),
                        }
                    )
        except (KeyError, TypeError, ValueError) as e:
            raise DataStructureError(
                f"SMARD unit metadata structure change detected: {e!r}"
            ) from e

        if not rows:
            raise DataStructureError("SMARD unit metadata lists no unit with a series.")
        return pd.DataFrame(rows)

    def _get_index(self, pid: int, region: str) -> list[int]:
        """Get a unit's weekly chunk starts (epoch ms), once per run.

        Args:
            pid (int): The unit's production ID.
            region (str): The unit's control area, e.g. '50Hertz'.

        Returns:
            list[int]: The chunk starts, empty for a unit without values.

        Raises:
            DataStructureError: If the index isn't SMARD's known structure.
        """
        if (pid, region) not in self._indices:
            url = f"{CHART_URL.format(pid=pid, region=region)}index_{RESOLUTION}.json"
            try:
                self._indices[(pid, region)] = [
                    int(t) for t in self._get_json(url)["timestamps"]
                ]
            except (KeyError, TypeError, ValueError) as e:
                raise DataStructureError(f"SMARD index structure change: {url}") from e
        return self._indices[(pid, region)]

    def _get_series(self, url: str) -> list:
        """Get one weekly chunk's points ([epoch ms, value or None], ...).

        Args:
            url (str): The chunk's URL.

        Returns:
            list: The chunk's points.

        Raises:
            DataStructureError: If the chunk isn't SMARD's known structure.
        """
        series = self._get_json(url).get("series")
        if not isinstance(series, list) or not all(
            isinstance(p, list)
            and len(p) == 2
            and isinstance(p[0], int)
            and (p[1] is None or isinstance(p[1], (int, float)))
            for p in series
        ):
            raise DataStructureError(f"SMARD chunk structure change: {url}")
        return series

    def _get_json(self, url: str) -> dict:
        """Get a JSON file from SMARD, spaced and waiting out refused connections.

        Args:
            url (str): The file's URL.

        Returns:
            dict: The file's content.

        Raises:
            requests.exceptions.RequestException: If the request fails (after waiting out
                MAX_REFUSALS refused connections), for the base class to retry or skip.
        """
        refusals = 0
        while True:
            time.sleep(max(0.0, self._last_request + REQUEST_INTERVAL - time.time()))
            self._last_request = time.time()
            try:
                response = self._session.get(url, timeout=TIMEOUT)
                response.raise_for_status()
                return response.json()
            except requests.exceptions.ConnectionError:
                refusals += 1
                if refusals > MAX_REFUSALS:
                    raise
                logger.warning(
                    f"SMARD refused the connection ({refusals}/{MAX_REFUSALS}). "
                    f"Waiting {REFUSAL_WAIT}s."
                )
                time.sleep(REFUSAL_WAIT)
