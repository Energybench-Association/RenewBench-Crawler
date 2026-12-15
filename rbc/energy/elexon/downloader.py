"""ELEXON DATA DOWNLOADER.

Access of Elexon's Insights Solution API (BMRS) for the B1610 dataset (actual generation
output per BM unit) and its BM unit reference list.
"""

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd
import requests
from loguru import logger

from rbc.energy.utils.downloading import WORKERS, DownloadTask, EnergyDownloader
from rbc.utils.errors import DataStructureError, MissingDataError
from rbc.utils.io import write_df_to_csv

URL_ROOT = "https://data.elexon.co.uk/bmrs/api/v1/"
URL_B1610 = f"{URL_ROOT}datasets/B1610/stream"
URL_BM_UNITS = f"{URL_ROOT}reference/bmunits/all"

TZ = "Europe/London"  # settlement days and periods are GB local time
TRES = "30min"  # one settlement period
MIN_YEAR = 2019
MIN_DATE = "2019-02-01"  # first settlement day the API has data for (checked 2026-12)
TIMEOUT = 300  # a day's stream is ~20-50 MB of JSON

# Settlement runs, in order: Interim Information, Initial Settlement, Reconciliation 1-3,
# Final Reconciliation, Dispute Final. The API serves only the latest run per period.
RUN_TYPES = ["II", "SF", "R1", "R2", "R3", "RF", "DF"]
FINAL_RUN_TYPES = ["RF", "DF"]  # no further revision expected (s. data_sources.md)

EXPECTED_COLS = [
    "dataset",
    "psrType",
    "bmUnit",
    "nationalGridBmUnitId",
    "settlementDate",
    "settlementPeriod",
    "halfHourEndTime",
    "settlementRunType",
    "publishTime",
    "quantity",
]
BM_UNITS_DIR = "bmunits"  # subfolder of the raw data for the reference list


class ElexonDownloader(EnergyDownloader):
    """Elexon B1610 data downloader.

    Saves one CSV per settlement day (GB local day) and only once the day is final (all
    rows from a final settlement run, s. FINAL_RUN_TYPES): a day not yet final keeps its
    checkpoint at 0 and is tried again in the next run.

    Attributes:
        _pending (set[str]): Identifiers of tasks whose day isn't published or final yet.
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
        self._pending: set[str] = set()
        self._pending_lock = threading.Lock()
        self._check_connection(
            lambda: requests.get(URL_BM_UNITS, timeout=30, stream=True), "Elexon"
        )

        logger.info(f"Elexon Downloader initialized for:\n- years:\t\t{years}")

    def download_data(self) -> None:
        """Save the BM unit reference list and each settlement day's B1610 data to CSV."""
        self.download_bm_units()

        dates = [d for d in self._get_date_list() if d >= MIN_DATE]
        tasks = [DownloadTask(date=d, temporal_resolution=TRES) for d in dates]
        if not tasks:
            logger.warning(f"No settlement days from {MIN_DATE} in years {self.years}.")
            return

        logger.info(
            f"Downloading tasks: {tasks[0].identifier} --- {tasks[-1].identifier}"
        )
        with ThreadPoolExecutor(max_workers=WORKERS) as executor:
            executor.map(self._threading_wrapper, tasks)

    def download_bm_units(self) -> Path:
        """Save Elexon's current BM unit reference list (names, fuels, types, parties).

        The list holds only the BM units registered today, so it's saved once per
        download, named by its date (e.g. 'bmunits/bmunits_2026-12-15.csv').

        Returns:
            Path: The CSV's path.

        Raises:
            requests.HTTPError: If the request fails.
            DataStructureError: If the list misses the BM unit ID column.
        """
        response = requests.get(URL_BM_UNITS, timeout=TIMEOUT)
        response.raise_for_status()
        df = pd.DataFrame(response.json())
        if "elexonBmUnit" not in df.columns:
            raise DataStructureError(
                "Elexon BM unit reference structure change detected! "
                "Missing column 'elexonBmUnit'."
            )

        today = self.today.strftime("%Y-%m-%d")
        path = Path(self.output_path, BM_UNITS_DIR, f"bmunits_{today}.csv")
        write_df_to_csv(df, path)
        return path

    # ------------------------------------------------------------------
    # HOOKS (s. EnergyDownloader)
    # ------------------------------------------------------------------
    def _download_task_data(self, task: DownloadTask) -> int:
        """Download a task's data (s. `EnergyDownloader`), keeping pending days at 0.

        Args:
            task (DownloadTask): The metadata for a task to download data for.

        Returns:
            int: 1 if the day was saved or skipped for good, 0 to try again next run.
        """
        status = super()._download_task_data(task)
        with self._pending_lock:
            pending = task.identifier in self._pending
        return 0 if pending else status

    def _get_task_data(self, task: DownloadTask) -> pd.DataFrame:  # type: ignore[override]
        """Get one settlement day's B1610 rows, once they come from a final run.

        The API filters by the half-hours' UTC start, both ends included, so the local day
        is asked for from its first to its last half-hour start in UTC (46 or 50
        settlement periods on DST change days). First only the day's first half-hour is
        asked for, so a day that isn't final yet is never downloaded in full.

        Args:
            task (DownloadTask): The metadata of a downloading task, here: date (YYYY-MM-DD)

        Returns:
            pd.DataFrame: The day's rows with the columns as per EXPECTED_COLS.

        Raises:
            MissingDataError: If the day has no data (yet) or isn't final yet.
            DataStructureError: If the data structure changed and relevant columns are now
                missing, or rows of other days are returned.
        """
        first, last = self._get_day_window(task.date)

        df_first = self._request(first, first)
        self._check_final(task, df_first)  # cheap check before the full day

        df = self._request(first, last)
        missing_cols = [c for c in EXPECTED_COLS if c not in df.columns]
        if missing_cols:
            raise DataStructureError(
                f"Elexon B1610 structure change detected for '{task.identifier}'! "
                f"Missing columns: {missing_cols}"
            )
        if (other := df["settlementDate"] != task.date).any():
            raise DataStructureError(
                f"Elexon B1610 returned rows of other settlement days for "
                f"'{task.identifier}': {sorted(set(df.loc[other, 'settlementDate']))}"
            )
        self._check_final(task, df)

        return df[EXPECTED_COLS]

    # ------------------------------------------------------------------
    # HELPERS
    # ------------------------------------------------------------------
    @staticmethod
    def _get_day_window(date: str) -> tuple[str, str]:
        """Get a GB settlement day's first and last half-hour start in UTC.

        Args:
            date (str): The settlement day (GB local), e.g. '2024-10-27'.

        Returns:
            tuple[str, str]: The first and last half-hour's UTC start, as the API takes
                them, e.g. ('2024-10-26T23:00Z', '2024-10-27T23:30Z').
        """
        start = pd.Timestamp(date).tz_localize(TZ).tz_convert("UTC")
        end = (pd.Timestamp(date) + pd.Timedelta(days=1)).tz_localize(TZ)
        last = end.tz_convert("UTC") - pd.Timedelta(minutes=30)
        return start.strftime("%Y-%m-%dT%H:%MZ"), last.strftime("%Y-%m-%dT%H:%MZ")

    @staticmethod
    def _request(start: str, end: str) -> pd.DataFrame:
        """Request the B1610 rows of the half-hours starting from `start` to `end` (UTC).

        Args:
            start (str): The first half-hour's UTC start, e.g. '2024-07-01T23:00Z'.
            end (str): The last half-hour's UTC start, e.g. '2024-07-02T22:30Z'.

        Returns:
            pd.DataFrame: The rows as the API returns them, empty if there are none.

        Raises:
            requests.HTTPError: If the request fails (retried by `EnergyDownloader`).
        """
        response = requests.get(
            URL_B1610,
            params={"settlementDateFrom": start, "settlementDateTo": end},
            timeout=TIMEOUT,
        )
        response.raise_for_status()
        return pd.DataFrame(response.json())

    def _check_final(self, task: DownloadTask, df: pd.DataFrame) -> None:
        """Raise and mark the task pending if its rows are missing or not final yet.

        Args:
            task (DownloadTask): The metadata of a downloading task.
            df (pd.DataFrame): The rows returned for the task (or part of its day).

        Raises:
            MissingDataError: If there are no rows, or rows of a non-final run.
            DataStructureError: If a run type is unknown.
        """
        if df.empty:
            reason = "no data published (yet)"
        else:
            if "settlementRunType" not in df.columns:
                raise DataStructureError(
                    f"Elexon B1610 structure change detected for '{task.identifier}'! "
                    "Missing column 'settlementRunType'."
                )
            runs = set(df["settlementRunType"].astype("string").fillna("<missing>"))
            if unknown := sorted(runs - set(RUN_TYPES)):
                raise DataStructureError(
                    f"Unknown settlement run types for '{task.identifier}': {unknown}"
                )
            if runs <= set(FINAL_RUN_TYPES):
                return
            reason = f"settlement runs {sorted(runs)} aren't final {FINAL_RUN_TYPES}"

        with self._pending_lock:
            self._pending.add(task.identifier)
        raise MissingDataError(f"{reason}. Pending: tried again in the next run.")
