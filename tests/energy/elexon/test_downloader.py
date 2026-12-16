# tests/energy/elexon/test_downloader.py
"""Tests for Elexon energy data downloader."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from requests import exceptions

from rbc.energy.elexon import ElexonDownloader
from rbc.energy.elexon.downloader import (
    BM_UNITS_DIR,
    EXPECTED_COLS,
    MIN_DATE,
    TRES,
    URL_B1610,
)
from rbc.energy.utils.downloading import DownloadTask
from rbc.utils.errors import DataStructureError, MissingDataError

MODULE = "rbc.energy.elexon.downloader"


# ----------------------------------
# Fixtures
# ----------------------------------
@pytest.fixture
def downloader(tmp_path: Path) -> ElexonDownloader:
    """Provides an ElexonDownloader instance with a mocked, positive connection check.

    Args:
        tmp_path (Path): Path to the temporary directory.

    Returns:
        ElexonDownloader: ElexonDownloader instance.
    """
    with patch(f"{MODULE}.requests.get") as mock_get:
        mock_get.return_value = MagicMock(status_code=200)
        return ElexonDownloader(output_path=tmp_path, years=[2024], resume=False)


@pytest.fixture
def task() -> DownloadTask:
    """A settlement day's task (the autumn DST change day, 50 settlement periods).

    Returns:
        DownloadTask: The task.
    """
    return DownloadTask(date="2024-10-27", temporal_resolution=TRES)


def get_rows(date: str, runs: list[str]) -> list[dict]:
    """Get B1610 rows as the API returns them, one per run type given.

    Args:
        date (str): The settlement day.
        runs (list[str]): The rows' settlement run types.

    Returns:
        list[dict]: The rows (JSON records).
    """
    row: dict[str, object] = {c: None for c in EXPECTED_COLS}
    row.update(
        {
            "dataset": "B1610",
            "bmUnit": "T_A-1",
            "settlementDate": date,
            "settlementPeriod": 1,
            "halfHourEndTime": f"{date}T00:30:00",
            "quantity": 1.5,
        }
    )
    return [{**row, "settlementRunType": run} for run in runs]


def mock_response(rows: list[dict]) -> MagicMock:
    """A mocked requests response returning the rows as JSON.

    Args:
        rows (list[dict]): The rows.

    Returns:
        MagicMock: The response.
    """
    response = MagicMock(status_code=200)
    response.json.return_value = rows
    return response


# ----------------------------------
# Tests - Initialization & tasks
# ----------------------------------
def test_downloader_initialization_invalid_access(tmp_path: Path) -> None:
    """Failure path: an unreachable API raises a ConnectionError.

    Args:
        tmp_path (Path): Path to the temporary directory.
    """
    with patch(f"{MODULE}.requests.get") as mock_get:
        mock_get.side_effect = exceptions.ConnectionError("refused")
        with pytest.raises(ConnectionError, match="Elexon"):
            ElexonDownloader(output_path=tmp_path, years=[2024])


def test_download_data_starts_at_min_date(tmp_path: Path) -> None:
    """Happy path: days before the first settlement day with data aren't tasks.

    Args:
        tmp_path (Path): Path to the temporary directory.
    """
    with patch(f"{MODULE}.requests.get"):
        downloader = ElexonDownloader(output_path=tmp_path, years=[2019])

    with (
        patch.object(downloader, "download_bm_units"),
        patch.object(downloader, "_threading_wrapper") as wrapper,
    ):
        downloader.download_data()

    tasks = [c.args[0] for c in wrapper.call_args_list]  # threads: in any order
    dates = sorted(t.date for t in tasks)
    assert dates[0] == MIN_DATE
    assert dates[-1] == "2019-12-31"
    assert len(dates) == 334  # 2019-02-01 to 2019-12-31
    assert {t.temporal_resolution for t in tasks} == {TRES}


@pytest.mark.parametrize(
    "date, first, last",
    [
        ("2024-07-01", "2024-06-30T23:00Z", "2024-07-01T22:30Z"),  # summer time
        ("2024-12-01", "2024-12-01T00:00Z", "2024-12-01T23:30Z"),  # winter time
        ("2024-03-31", "2024-03-31T00:00Z", "2024-03-31T22:30Z"),  # 46 periods
        ("2024-10-27", "2024-10-26T23:00Z", "2024-10-27T23:30Z"),  # 50 periods
    ],
)
def test_day_window_in_utc(date: str, first: str, last: str) -> None:
    """Happy path: a GB local day's first and last half-hour start in UTC.

    Args:
        date (str): The settlement day.
        first (str): The expected first half-hour start.
        last (str): The expected last half-hour start.
    """
    assert ElexonDownloader._get_day_window(date) == (first, last)


# ----------------------------------
# Tests - Task data
# ----------------------------------
def test_get_task_data_final_day(
    downloader: ElexonDownloader, task: DownloadTask
) -> None:
    """Happy path: a final day is requested by its UTC window and returned.

    Args:
        downloader (ElexonDownloader): Instance of ElexonDownloader class.
        task (DownloadTask): The task.
    """
    rows = get_rows(task.date, ["RF", "DF"])
    with patch(f"{MODULE}.requests.get", return_value=mock_response(rows)) as get:
        df = downloader._get_task_data(task)

    assert df.columns.tolist() == EXPECTED_COLS
    assert len(df) == 2
    first_call, full_call = get.call_args_list
    assert first_call.args[0] == URL_B1610
    assert first_call.kwargs["params"] == {
        "settlementDateFrom": "2024-10-26T23:00Z",
        "settlementDateTo": "2024-10-26T23:00Z",
    }
    assert full_call.kwargs["params"]["settlementDateTo"] == "2024-10-27T23:30Z"


@pytest.mark.parametrize(
    "rows, match",
    [
        ([], "no data published"),
        (get_rows("2024-10-27", ["RF", "R3"]), "aren't final"),
    ],
)
def test_pending_days_are_retried(
    downloader: ElexonDownloader, task: DownloadTask, rows: list[dict], match: str
) -> None:
    """Failure path: days without data or with non-final runs stay pending (status 0).

    Args:
        downloader (ElexonDownloader): Instance of ElexonDownloader class.
        task (DownloadTask): The task (of a past year: MissingDataError alone skips it).
        rows (list[dict]): The rows the API returns.
        match (str): The expected error message part.
    """
    with patch(f"{MODULE}.requests.get", return_value=mock_response(rows)):
        with pytest.raises(MissingDataError, match=match):
            downloader._get_task_data(task)
        assert downloader._download_task_data(task) == 0

    assert not Path(downloader.output_path, TRES, f"{task.date}.csv").exists()


def test_final_day_is_saved(downloader: ElexonDownloader, task: DownloadTask) -> None:
    """Happy path: a final day is saved as '<tres>/<date>.csv' (status 1).

    Args:
        downloader (ElexonDownloader): Instance of ElexonDownloader class.
        task (DownloadTask): The task.
    """
    rows = get_rows(task.date, ["DF"])
    with patch(f"{MODULE}.requests.get", return_value=mock_response(rows)):
        assert downloader._download_task_data(task) == 1

    saved = pd.read_csv(Path(downloader.output_path, TRES, f"{task.date}.csv"))
    assert saved["settlementRunType"].tolist() == ["DF"]


@pytest.mark.parametrize(
    "rows, match",
    [
        (get_rows("2024-10-27", ["XX"]), "Unknown settlement run types"),
        (get_rows("2024-10-28", ["RF"]), "other settlement days"),
        ([{"settlementRunType": "RF"}], "Missing columns"),
        ([{"dataset": "B1610"}], "Missing column 'settlementRunType'"),
    ],
)
def test_structure_changes_raise(
    downloader: ElexonDownloader, task: DownloadTask, rows: list[dict], match: str
) -> None:
    """Failure path: unknown runs, other days' rows and missing columns raise.

    Args:
        downloader (ElexonDownloader): Instance of ElexonDownloader class.
        task (DownloadTask): The task.
        rows (list[dict]): The rows the API returns.
        match (str): The expected error message part.
    """
    with patch(f"{MODULE}.requests.get", return_value=mock_response(rows)):
        with pytest.raises(DataStructureError, match=match):
            downloader._get_task_data(task)


# ----------------------------------
# Tests - BM unit reference list
# ----------------------------------
def test_download_bm_units(downloader: ElexonDownloader) -> None:
    """Happy and failure path: the list is saved by date, a changed one raises.

    Args:
        downloader (ElexonDownloader): Instance of ElexonDownloader class.
    """
    units = [{"elexonBmUnit": "T_A-1", "bmUnitName": "A", "fuelType": "WIND"}]
    with patch(f"{MODULE}.requests.get", return_value=mock_response(units)):
        path = downloader.download_bm_units()

    assert path.parent == Path(downloader.output_path, BM_UNITS_DIR)
    assert path.name == f"bmunits_{downloader.today:%Y-%m-%d}.csv"
    assert pd.read_csv(path)["bmUnitName"].tolist() == ["A"]

    with patch(f"{MODULE}.requests.get", return_value=mock_response([{"x": 1}])):
        with pytest.raises(DataStructureError, match="elexonBmUnit"):
            downloader.download_bm_units()
