# tests/energy/pse/test_downloader.py
"""Tests for PSE energy data downloader."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from rbc.energy.pse import PseDownloader
from rbc.energy.pse.downloader import EXPECTED_COLS_API, URL_API
from rbc.energy.utils.downloading import DownloadTask
from rbc.utils.errors import DataStructureError, MissingDataError

LEGACY_HEADER = "Doba;Data publikacji;Kod;Nazwa;Tryb pracy;1;2;2A;" + ";".join(
    str(h) for h in range(3, 25)
)


# ----------------------------------
# Fixtures
# ----------------------------------
@pytest.fixture
def init_args(tmp_path: Path) -> dict:
    """Creates a basic setup with a temporary directory.

    Args:
        tmp_path (Path): Path to the temporary directory.

    Returns:
        dict: initialization arguments.
    """
    return {"output_path": tmp_path, "years": [2024], "resume": False}


@pytest.fixture
def downloader(init_args: dict) -> PseDownloader:
    """Provides a PseDownloader instance with a mocked, positive connection check.

    Args:
        init_args (dict): Arguments used to initialize a PseDownloader instance.

    Returns:
        PseDownloader: PseDownloader instance.
    """
    with patch("rbc.energy.pse.downloader.requests.get") as mock_get:
        mock_get.return_value = MagicMock(status_code=200)
        return PseDownloader(**init_args)


def _api_row(code: str = "BEL 2-02", value: float = 1.0) -> dict:
    """One `gen-jw` row as the API gives it.

    Args:
        code (str, optional): The unit's code. Defaults to "BEL 2-02".
        value (float, optional): The value in MW. Defaults to 1.0.

    Returns:
        dict: The row.
    """
    row: dict[str, object] = {c: "x" for c in EXPECTED_COLS_API}
    row.update(resource_code=code, value=value, business_date="2025-01-01")
    return row


def _response(json: dict | None = None, content: bytes = b"") -> MagicMock:
    """A mocked, successful response.

    Args:
        json (dict | None, optional): Its JSON. Defaults to None.
        content (bytes, optional): Its content. Defaults to b"".

    Returns:
        MagicMock: The response.
    """
    return MagicMock(status_code=200, json=lambda: json, content=content)


# ----------------------------------
# Tests - Initialization & tasks
# ----------------------------------
def test_downloader_initialization(downloader: PseDownloader, init_args: dict) -> None:
    """Happy path for class initialization.

    Args:
        downloader (PseDownloader): Instance of PseDownloader class.
        init_args (dict): Arguments used to initialize a PseDownloader instance.
    """
    assert downloader.years == init_args["years"]
    assert downloader.checkpoint == {}


def test_years_before_legacy_report_are_filtered(init_args: dict) -> None:
    """Happy path: years before the legacy report's first (2015) are left out.

    Args:
        init_args (dict): Arguments used to initialize a PseDownloader instance.
    """
    with patch("rbc.energy.pse.downloader.requests.get"):
        downloader = PseDownloader(**{**init_args, "years": [2014, 2015]})
    assert downloader.years == [2015]


def test_tasks_switch_to_api_on_its_first_day(downloader: PseDownloader) -> None:
    """Happy path: days until 2024-06-13 are legacy (1h), from 2024-06-14 API (15min).

    Args:
        downloader (PseDownloader): Instance of PseDownloader class.
    """
    with patch("rbc.energy.pse.downloader.ThreadPoolExecutor") as executor:
        downloader.download_data()
    tasks = list(executor.return_value.__enter__.return_value.map.call_args[0][1])
    by_date = {t.date: t.temporal_resolution for t in tasks}

    assert by_date["2024-06-13"] == "1h"
    assert by_date["2024-06-14"] == "15min"


# ----------------------------------
# Tests - API (gen-jw)
# ----------------------------------
def test_api_follows_pages(downloader: PseDownloader) -> None:
    """Happy path: all pages are read through 'nextLink', the first with the filter.

    Args:
        downloader (PseDownloader): Instance of PseDownloader class.
    """
    pages = [
        _response({"value": [_api_row("A")], "nextLink": "https://next"}),
        _response({"value": [_api_row("B")]}),
    ]
    task = DownloadTask(date="2025-01-01", temporal_resolution="15min")
    with patch("rbc.energy.pse.downloader.requests.get", side_effect=pages) as get:
        df = downloader._get_task_data(task)

    assert df["resource_code"].tolist() == ["A", "B"]
    assert list(df.columns) == EXPECTED_COLS_API
    assert get.call_args_list[0].args[0] == URL_API
    assert "2025-01-01" in get.call_args_list[0].kwargs["params"]["$filter"]
    assert get.call_args_list[1].args[0] == "https://next"


@pytest.mark.parametrize(
    "rows, error",
    [
        ([], MissingDataError),
        ([{"resource_code": "A", "value": 1.0}], DataStructureError),
    ],
)
def test_api_empty_or_changed_raises(
    downloader: PseDownloader, rows: list[dict], error: type[Exception]
) -> None:
    """Failure path: no rows is missing data, missing columns a structure change.

    Args:
        downloader (PseDownloader): Instance of PseDownloader class.
        rows (list[dict]): The API's rows.
        error (type[Exception]): The expected error type.
    """
    task = DownloadTask(date="2025-01-01", temporal_resolution="15min")
    with patch(
        "rbc.energy.pse.downloader.requests.get",
        return_value=_response({"value": rows}),
    ):
        with pytest.raises(error):
            downloader._get_task_data(task)


# ----------------------------------
# Tests - legacy CSV export
# ----------------------------------
def test_legacy_csv_is_melted_with_plant_names(downloader: PseDownloader) -> None:
    """Happy path: one row per unit and hour, plant names without the unit part.

    Args:
        downloader (PseDownloader): Instance of PseDownloader class.
    """
    hours = ";".join(["1,5"] * 25)
    csv = (
        f"{LEGACY_HEADER}\n"
        f"20231029;20231103135315;BEL 2-02;Bełchatów B02;Generacja;{hours}\n"
        f"20231029;20231103135315;EGF_4S09;Gryfino Blok 9;Generacja;{hours}\n"
        f"20231029;20231103135315;ZRN 4-01;Żarnowiec H1;Pompowanie;{hours}\n"
    ).encode("cp1250")
    task = DownloadTask(date="2023-10-29", temporal_resolution="1h")
    with patch(
        "rbc.energy.pse.downloader.requests.get",
        return_value=_response(content=csv),
    ) as get:
        df = downloader._get_task_data(task)

    assert get.call_args.args[0].endswith("/data/20231029")
    assert len(df) == 3 * 25
    assert df["hour"].unique().tolist()[:4] == ["1", "2", "2A", "3"]
    assert df["power_plant"].unique().tolist() == ["Bełchatów", "Gryfino", "Żarnowiec"]
    assert df["business_date"].unique().tolist() == ["2023-10-29"]
    assert df["publication_ts"].unique().tolist() == ["2023-11-03 13:53:15"]
    assert (df["value"] == 1.5).all()


@pytest.mark.parametrize(
    "csv, error",
    [
        (f"{LEGACY_HEADER}\n", MissingDataError),
        ("Doba;Kod;1\n20231029;A;1,0\n", DataStructureError),
    ],
)
def test_legacy_empty_or_changed_raises(
    downloader: PseDownloader, csv: str, error: type[Exception]
) -> None:
    """Failure path: no rows is missing data, missing columns a structure change.

    Args:
        downloader (PseDownloader): Instance of PseDownloader class.
        csv (str): The CSV export.
        error (type[Exception]): The expected error type.
    """
    task = DownloadTask(date="2023-10-29", temporal_resolution="1h")
    with patch(
        "rbc.energy.pse.downloader.requests.get",
        return_value=_response(content=csv.encode("cp1250")),
    ):
        with pytest.raises(error):
            downloader._get_task_data(task)


def test_download_saves_one_csv_per_day(downloader: PseDownloader) -> None:
    """Happy path: a task's rows are saved as '<tres>/<day>.csv'.

    Args:
        downloader (PseDownloader): Instance of PseDownloader class.
    """
    task = DownloadTask(date="2025-01-01", temporal_resolution="15min")
    with patch(
        "rbc.energy.pse.downloader.requests.get",
        return_value=_response({"value": [_api_row()]}),
    ):
        assert downloader._download_task_data(task) == 1

    saved = pd.read_csv(Path(downloader.output_path, "15min", "2025-01-01.csv"))
    assert saved["resource_code"].tolist() == ["BEL 2-02"]
