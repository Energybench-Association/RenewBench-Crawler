"""RTE DATA DOWNLOADER.

Access of RTE's (Réseau de Transport d'Électricité) Actual Generation API, resource
`actual_generations_per_unit` (s. https://data.rte-france.com, API "Actual Generation"):
- OAuth 2.0 client credentials: the application's base64 'client_id:client_secret' is
  exchanged for a bearer token (valid for an hour) at the token endpoint.
- one request per at most 7 local calendar days (RTE's limit), answering every unit's
  hourly values in that span: per unit its EIC code, name and production type, per hour
  its start, end (local time with UTC offset), last update and value (MW).
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd
import requests
from loguru import logger

from rbc.energy.utils.downloading import WORKERS, DownloadTask, EnergyDownloader
from rbc.energy.utils.temporal import get_period_bounds
from rbc.utils.errors import (
    DataStructureError,
    InvalidError,
    MissingDataError,
    RateLimitError,
)

URL_BASE = "https://digital.iservices.rte-france.com"
TOKEN_URL = f"{URL_BASE}/token/oauth/"
DATA_URL = f"{URL_BASE}/open_api/actual_generation/v1/actual_generations_per_unit"

TZ = "Europe/Paris"  # RTE answers in French local time (with its UTC offset)
MIN_YEAR = 2011  # first values: 2011-12-13 (RTE's user guide, confirmed: none before)
TEMPORAL_RESOLUTION = "1h"
# Local calendar days per request (RTE: error ACTUALGEN_PERUNIT_F03 beyond)
MAX_DAYS = 7
# Months that ended less than this long ago aren't downloaded yet: RTE revises values for
# months (up to ~6 months seen) and serves only the latest, so a month is downloaded once
# most revisions are in.
PUBLICATION_LAG = pd.DateOffset(months=6)
TOKEN_MARGIN = 300  # s before a token's expiry that a new one is requested
# RTE's 403 means a key without the API's subscription, but it also answered 403 now and
# then for valid requests (2 of ~870 with 4 workers, fine when sent again): wait these
# seconds and send again, then stop the run (s. `_get_json`).
FORBIDDEN_WAITS = (30, 60, 120)
TIMEOUT = 120  # s

# Columns saved as raw: one row per unit and hour, as RTE reports them (s. data_sources.md)
RAW_COLS = [
    "eic_code",
    "name",
    "production_type",
    "start_date",
    "end_date",
    "updated_date",
    "value",
]


class RteDownloader(EnergyDownloader):
    """RTE data downloader.

    Downloads one CSV per local month (Europe/Paris) with every unit's hourly values in
    it, requested in spans of at most MAX_DAYS days.

    Attributes:
        _api_key (str): The application's base64 'client_id:client_secret'.
        _session (requests.Session): The session all requests share.
        _token_lock (threading.Lock): Lock for requesting a token once for all threads.
        _token (str | None): The current bearer token.
        _token_expiry (float): When the current token expires (epoch seconds).
    """

    def __init__(
        self,
        api_key: str,
        output_path: Path,
        years: list[int],
        resume: bool = True,
    ) -> None:
        """Initializes the instance and gets a first token.

        Args:
            api_key (str): The RTE application's base64 'client_id:client_secret', as the
                Data portal shows it ("Copier en base 64").
            output_path (Path): Path to the output directory.
            years (list[int]): List of years to get data for.
            resume (bool, optional): Whether to resume from a previous download (True)
                or start from scratch (False). Defaults to True.

        Raises:
            ConnectionError: If RTE's token endpoint isn't reachable or refuses the key.
        """
        super().__init__(
            output_path=output_path, years=years, start_year=MIN_YEAR, resume=resume
        )
        self._api_key = api_key
        self._session = requests.Session()
        self._token_lock = threading.Lock()
        self._token: str | None = None
        self._token_expiry = 0.0
        self._check_token()

        logger.info(f"RTE Downloader initialized for:\n- years:\t\t{years}")

    def download_data(self) -> None:
        """Download every month of the given years that ended PUBLICATION_LAG ago."""
        published_by = self.today.tz_localize(TZ) - PUBLICATION_LAG
        months = [
            m
            for m in self._get_month_list()
            if get_period_bounds(m, TZ)[1] <= published_by
        ]
        if not months:
            logger.warning(
                f"No month of {self.years} ended {PUBLICATION_LAG.months} months ago: "
                f"nothing to do."
            )
            return

        tasks = [
            DownloadTask(date=m, temporal_resolution=TEMPORAL_RESOLUTION)
            for m in months
        ]
        logger.info(
            f"Downloading tasks: {tasks[0].identifier} --- {tasks[-1].identifier}"
        )
        with ThreadPoolExecutor(max_workers=WORKERS) as executor:
            executor.map(self._threading_wrapper, tasks)

    def _get_task_data(self, task: DownloadTask) -> pd.DataFrame:  # type: ignore[override]
        """Get all units' hourly values of one local month, a span at a time.

        Args:
            task (DownloadTask): The metadata of a downloading task, here: date (YYYY-MM)

        Returns:
            pd.DataFrame: One row per unit and hour (s. RAW_COLS), as RTE reports it.

        Raises:
            MissingDataError: If no unit has a value in the month.
            DataStructureError: If an answer isn't RTE's known structure.
        """
        rows: list[dict] = []
        for start, end in _get_spans(task.date):
            answer = self._get_json({"start_date": start, "end_date": end})
            rows += _flatten(answer, task.date)

        if not rows:
            raise MissingDataError("No unit has a value in this month.")

        # by unit, each in RTE's (chronological) order: local times with UTC offsets
        # don't sort as text where the clocks go back
        df = pd.DataFrame(rows, columns=RAW_COLS)
        return df.sort_values("eic_code", kind="stable")

    # ------------------------------------------------------------------
    # HELPERS
    # ------------------------------------------------------------------
    def _get_json(self, params: dict[str, str]) -> dict:
        """Get one span's answer, with a valid token (renewed once if refused).

        A 403 is sent again after FORBIDDEN_WAITS, as RTE answers it now and then for
        valid requests (the key and subscription were checked on initialization).

        Args:
            params (dict[str, str]): The request's 'start_date' and 'end_date'.

        Returns:
            dict: The answer.

        Raises:
            InvalidError: If RTE rejects the request itself (HTTP 400, e.g. a span too
                long): a bug in the spans, so the run is stopped.
            RateLimitError: If RTE still answers 403 after FORBIDDEN_WAITS: the run is
                stopped rather than the month skipped for good.
            requests.exceptions.HTTPError: For other failed requests, for the base class
                to retry or skip (s. `EnergyDownloader._download_task_data`).
        """
        renewed = False
        forbidden = 0
        while True:
            response = self._session.get(
                DATA_URL,
                params=params,
                headers={
                    "Authorization": f"Bearer {self._get_token()}",
                    "Accept": "application/json",
                },
                timeout=TIMEOUT,
            )
            if response.status_code == 401 and not renewed:
                logger.info("RTE refused the token: requesting a new one.")
                renewed = True
                with self._token_lock:
                    self._token = None
                continue
            if response.status_code == 403:
                if forbidden == len(FORBIDDEN_WAITS):
                    raise RateLimitError(
                        f"RTE still answers 403 for {params} after waiting "
                        f"{sum(FORBIDDEN_WAITS)}s: {_error_text(response)}"
                    )
                wait = FORBIDDEN_WAITS[forbidden]
                forbidden += 1
                logger.warning(
                    f"RTE answered 403 for {params} ({forbidden}/"
                    f"{len(FORBIDDEN_WAITS)}). Sending again in {wait}s."
                )
                time.sleep(wait)
                continue
            break

        if response.status_code == 400:
            raise InvalidError(
                f"RTE rejected the request {params}: {_error_text(response)}"
            )
        response.raise_for_status()
        return response.json()

    def _get_token(self) -> str:
        """Give a valid bearer token, requesting a new one shortly before it expires.

        Returns:
            str: The token.

        Raises:
            requests.exceptions.HTTPError: If RTE refuses the key.
        """
        with self._token_lock:
            if self._token is None or time.time() > self._token_expiry - TOKEN_MARGIN:
                response = self._request_token()
                response.raise_for_status()
            return self._token  # type: ignore[return-value]

    def _check_token(self) -> None:
        """Get a first token, to fail early on an unreachable endpoint or a wrong key.

        Raises:
            ConnectionError: If RTE's token endpoint isn't reachable or refuses the key.
        """
        try:
            response = self._request_token()
        except requests.exceptions.RequestException as e:
            logger.error("RTE initialization connectivity check failed!")
            raise ConnectionError(f"RTE token endpoint unreachable: {e}") from e

        if not response.ok:  # RTE's error names the cause, never the key
            raise ConnectionError(
                f"RTE refused the access key (api_key): {_error_text(response)}"
            )

    def _request_token(self) -> requests.Response:
        """Request a new bearer token with the application's key, keeping it if given.

        Returns:
            requests.Response: The token endpoint's response.

        Raises:
            DataStructureError: If a successful answer has no token.
        """
        response = self._session.post(
            TOKEN_URL,
            headers={
                "Authorization": f"Basic {self._api_key}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            timeout=TIMEOUT,
        )
        if response.ok:
            try:
                answer = response.json()
                self._token = answer["access_token"]
                self._token_expiry = time.time() + float(answer["expires_in"])
            except (KeyError, TypeError, ValueError) as e:
                raise DataStructureError(
                    f"RTE token answer structure change detected: {e!r}"
                ) from e
        return response


def _get_spans(month: str) -> list[tuple[str, str]]:
    """Split a local month into request spans of at most MAX_DAYS local calendar days.

    RTE counts the days of a span in local calendar days (a 7-day span over the night
    clocks go back lasts 7 days and an hour), so spans run from local midnight to local
    midnight, written with their UTC offset (e.g. '2025-10-25T00:00:00+02:00').

    Args:
        month (str): The local month, e.g. '2025-10'.

    Returns:
        list[tuple[str, str]]: The spans' start and end (exclusive), in order.
    """
    first = pd.Timestamp(month)
    following = first + pd.offsets.MonthBegin(1)
    starts = list(
        pd.date_range(first, following, freq=f"{MAX_DAYS}D", inclusive="left")
    )
    bounds = [*starts, following]
    local = [t.tz_localize(TZ).isoformat() for t in bounds]  # midnight exists in France
    return list(zip(local[:-1], local[1:]))


def _flatten(answer: dict, month: str) -> list[dict]:
    """Bring one span's answer into rows: one per unit and hour (s. RAW_COLS).

    Args:
        answer (dict): RTE's answer ({"actual_generations_per_unit": [...]}).
        month (str): The local month being downloaded (for the error message).

    Returns:
        list[dict]: The rows, empty if no unit has a value in the span.

    Raises:
        DataStructureError: If the answer isn't RTE's known structure.
    """
    try:
        rows = []
        for series in answer["actual_generations_per_unit"]:
            unit = series["unit"]
            for v in series["values"]:
                rows.append(
                    {
                        "eic_code": unit["eic_code"],
                        "name": unit["name"],
                        "production_type": unit["production_type"],
                        "start_date": v["start_date"],
                        "end_date": v["end_date"],
                        "updated_date": v["updated_date"],
                        "value": v["value"],
                    }
                )
    except (KeyError, TypeError) as e:
        raise DataStructureError(
            f"RTE answer structure change detected for '{month}': {e!r}"
        ) from e
    return rows


def _error_text(response: requests.Response) -> str:
    """Give RTE's error code and description of a failed request, else its text.

    Args:
        response (requests.Response): The failed request's response.

    Returns:
        str: E.g. 'ACTUALGEN_PERUNIT_F03: The API does not provide feedback ...'.
    """
    try:
        error = response.json()
        return f"{error['error']}: {error.get('error_description', '')}"
    except (ValueError, KeyError, TypeError):
        return f"status {response.status_code} ({response.text[:200]})"
