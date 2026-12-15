"""PSE DATA DOWNLOADER.

Access of PSE's (Polskie Sieci Elektroenergetyczne) generation per generating unit: its
report API (`gen-jw`, from 14 June 2024) and the legacy CSV export of the same report on
www.pse.pl (until 13 June 2024).
"""

import io
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd
import requests
from loguru import logger

from rbc.energy.utils.downloading import WORKERS, DownloadTask, EnergyDownloader
from rbc.utils.errors import DataStructureError, MissingDataError

URL_API = "https://api.raporty.pse.pl/api/gen-jw"
URL_LEGACY = "https://www.pse.pl/getcsv/-/export/csv/PL_GEN_MOC_JW_EPS/data/{date}"

MIN_YEAR = 2015  # the legacy report's first day: 2015-01-01
API_START = "2024-06-14"  # PSE's new reporting system (gen-jw) starts with this day
TRES_API = "15min"
TRES_LEGACY = "1h"
PAGE_SIZE = 20000  # rows per API page ('$first'); a day has ~10,000-14,000 rows

EXPECTED_COLS_API = [
    "dtime",
    "dtime_utc",
    "period",
    "period_utc",
    "business_date",
    "resource_code",
    "power_plant",
    "operating_mode",
    "operating_mode_eng",
    "value",
    "publication_ts",
    "publication_ts_utc",
]
# Map: the legacy CSV's id columns (Polish) → the raw layout's (the API's names, s. docs)
LEGACY_COLUMNS = {
    "Doba": "business_date",
    "Data publikacji": "publication_ts",
    "Kod": "resource_code",
    "Nazwa": "unit_name",
    "Tryb pracy": "operating_mode",
}
# The legacy CSV's hour columns, in time order ("2A": the hour the clocks repeat)
LEGACY_HOURS = ["1", "2", "2A", *[str(h) for h in range(3, 25)]]
# A legacy unit name's unit part, e.g. "Bełchatów B02", "Gryfino Blok 9", "Skawina Tg3"
UNIT_SUFFIX = re.compile(r"\s+(?:[Bb]lok\s+\d+|Bl\d+|[BH]\d+|Tg\d+|TGG)$")


class PseDownloader(EnergyDownloader):
    """PSE data downloader.

    One task per day: from the API (`gen-jw`, 15 min) from API_START on, from the legacy
    CSV export (hourly) before. Both are saved as one CSV per day in the same long layout
    (s. docs/data_sources.md), in `<output_path>/15min/` and `<output_path>/1h/`.
    """

    def __init__(
        self,
        output_path: Path,
        years: list[int],
        resume: bool = True,
    ) -> None:
        """Initializes the instance.

        Args:
            output_path (Path): Path to the output directory.
            years (list[int]): List of years to get data for.
            resume (bool, optional): Whether to resume from a previous download (True)
                or start from scratch (False). Defaults to True.

        Raises:
            ConnectionError: If the API isn't reachable.
        """
        super().__init__(
            output_path=output_path, years=years, start_year=MIN_YEAR, resume=resume
        )
        self._check_connection(
            lambda: requests.get(
                URL_API,
                params={"$filter": f"business_date eq '{API_START}'", "$first": "1"},
                timeout=30,
            ),
            "PSE",
        )

        logger.info(f"PSE Downloader initialized for:\n- years:\t\t{years}")

    def download_data(self) -> None:
        """Parse data for all given years from PSE and save to CSV (one per day)."""
        tasks = [
            DownloadTask(
                date=d, temporal_resolution=TRES_API if d >= API_START else TRES_LEGACY
            )
            for d in self._get_date_list()
        ]

        logger.info(
            f"Downloading tasks: {tasks[0].identifier} --- {tasks[-1].identifier}"
        )
        with ThreadPoolExecutor(max_workers=WORKERS) as executor:
            executor.map(self._threading_wrapper, tasks)

    def _get_task_data(self, task: DownloadTask) -> pd.DataFrame:  # type: ignore[override]
        """Get PSE generation data per generating unit for one specific day.

        Args:
            task (DownloadTask): The metadata of a downloading task, here: date (YYYY-MM-DD)
                and temporal resolution ("15min": API, "1h": legacy CSV export).

        Returns:
            pd.DataFrame: Dataframe for the day, in the raw layout (s. docs).

        Raises:
            MissingDataError: If PSE has no rows for the day.
            DataStructureError: If the data structure changed and relevant columns are now
                missing (this will cause the entire run to be killed).
        """
        if task.temporal_resolution == TRES_API:
            return self._get_from_api(task)
        return self._get_from_legacy_csv(task)

    @staticmethod
    def _get_from_api(task: DownloadTask) -> pd.DataFrame:
        """Get one day of the API's `gen-jw` rows, following its pages ('nextLink').

        Args:
            task (DownloadTask): The metadata of a downloading task, here: date (YYYY-MM-DD)

        Returns:
            pd.DataFrame: The day's rows as the API gives them (EXPECTED_COLS_API).

        Raises:
            MissingDataError: If the API has no rows for the day.
            DataStructureError: If columns of EXPECTED_COLS_API are missing.
            requests.exceptions.RequestException: If a request fails (retried by caller).
        """
        url: str | None = URL_API
        params: dict | None = {
            "$filter": f"business_date eq '{task.date}'",
            "$first": PAGE_SIZE,
        }
        rows: list[dict] = []
        while url:
            response = requests.get(url, params=params, timeout=120)
            response.raise_for_status()
            page = response.json()
            rows.extend(page["value"])
            url, params = page.get("nextLink"), None  # the link holds all parameters

        df = pd.DataFrame(rows)
        if df.empty:
            raise MissingDataError(f"No PSE 'gen-jw' rows for {task.date}.")

        if missing_cols := [c for c in EXPECTED_COLS_API if c not in df.columns]:
            raise DataStructureError(
                f"PSE 'gen-jw' structure change detected for '{task.identifier}'! "
                f"Missing columns: {missing_cols}"
            )
        return df[EXPECTED_COLS_API]

    @staticmethod
    def _get_from_legacy_csv(task: DownloadTask) -> pd.DataFrame:
        """Get one day of the legacy report's CSV export, as one row per unit and hour.

        The CSV (cp1250, ';', decimal ',') has one row per unit and mode, with one column
        per local hour ("1" to "24", "2A" for the hour the clocks repeat; on the day they
        skip one, the hour "2" is empty). It is melted into one row per hour ('hour' =
        the column's name), and each unit's plant name ('power_plant') is taken from its
        name ('unit_name') without the unit part (e.g. "Bełchatów B02" → "Bełchatów").

        Args:
            task (DownloadTask): The metadata of a downloading task, here: date (YYYY-MM-DD)

        Returns:
            pd.DataFrame: The day's rows with the columns business_date, publication_ts,
                resource_code, power_plant, unit_name, operating_mode, hour and value.

        Raises:
            MissingDataError: If the CSV has no rows for the day.
            DataStructureError: If id or hour columns are missing or unknown.
            requests.exceptions.RequestException: If a request fails (retried by caller).
        """
        response = requests.get(
            URL_LEGACY.format(date=task.date.replace("-", "")), timeout=120
        )
        response.raise_for_status()
        df = pd.read_csv(
            io.StringIO(response.content.decode("cp1250")),
            sep=";",
            decimal=",",
            dtype={"Doba": str, "Data publikacji": str},
        )
        if df.empty:
            raise MissingDataError(f"No PSE legacy report rows for {task.date}.")

        hours = [c for c in df.columns if c not in LEGACY_COLUMNS]
        missing_cols = [c for c in LEGACY_COLUMNS if c not in df.columns]
        if missing_cols or not set(hours) <= set(LEGACY_HOURS):
            raise DataStructureError(
                f"PSE legacy report structure change detected for '{task.identifier}'! "
                f"Missing columns: {missing_cols}, hour columns: {hours}"
            )

        df = df.rename(columns=LEGACY_COLUMNS)
        df["business_date"] = pd.to_datetime(df["business_date"], format="%Y%m%d")
        df["business_date"] = df["business_date"].dt.strftime("%Y-%m-%d")
        df["publication_ts"] = pd.to_datetime(
            df["publication_ts"], format="%Y%m%d%H%M%S"
        ).dt.strftime("%Y-%m-%d %H:%M:%S")
        df["power_plant"] = df["unit_name"].str.replace(UNIT_SUFFIX, "", regex=True)
        if (no_unit := df["power_plant"] == df["unit_name"]).any():
            logger.warning(
                f"{task.date}: no unit part found in the names "
                f"{sorted(df.loc[no_unit, 'unit_name'].unique())}: kept as plant names."
            )

        id_cols = [
            "business_date",
            "publication_ts",
            "resource_code",
            "power_plant",
            "unit_name",
            "operating_mode",
        ]
        df_long = df.melt(
            id_vars=id_cols, value_vars=hours, var_name="hour", value_name="value"
        )
        return df_long.reset_index(drop=True)
