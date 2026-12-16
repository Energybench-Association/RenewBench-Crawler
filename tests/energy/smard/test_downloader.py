# tests/energy/smard/test_downloader.py
"""Tests for SMARD energy data downloader."""

import copy
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
import requests

from rbc.energy.smard import SmardDownloader
from rbc.energy.smard import downloader as smard
from rbc.energy.utils.downloading import DownloadTask
from rbc.utils.errors import DataStructureError, MissingDataError

HOUR = 3_600_000  # ms
# 2025-02-24 00:00 and 2025-03-03 00:00 Europe/Berlin (Mondays: SMARD's chunk starts)
WEEK_1 = int(pd.Timestamp("2025-02-23 23:00", tz="UTC").timestamp() * 1000)
WEEK_2 = int(pd.Timestamp("2025-03-02 23:00", tz="UTC").timestamp() * 1000)
MARCH = int(
    pd.Timestamp("2025-02-28 23:00", tz="UTC").timestamp() * 1000
)  # 03-01 00:00

METADATA: dict[str, Any] = {
    "meta_data": {"version": 1},
    "plants": [
        {
            "name": "KW-Name.P1",
            "code": "P1",
            "company": "Company",
            "regionId": "50Hertz",
            "state": "KW-Land.Berlin",
            "country": "KW-Land.Deutschland",
            "coordinates": [52.4, 13.3],
            "blocks": [
                {
                    "id": "SEE000000000001",
                    "name": "KW-Name.SEE000000000001",
                    "blockCode": "11WD8XXXX0000001",
                    "productionId": 1,
                    "power": 115.0,
                    "resource": "KW-Energieträger.Wärme",
                    "status": "KW-Status.In Betrieb",
                    "commissioning": 2019,
                    "chp": "KW-JaNein.Ja",
                },
                {
                    "id": "SEE000000000002",
                    "name": "KW-Name.SEE000000000002",
                    "blockCode": "11WD8XXXX0000001",
                    "productionId": 1,  # same series as the block above
                    "power": 185.0,
                    "resource": "KW-Energieträger.Erdgas",
                    "status": "KW-Status.In Betrieb",
                    "commissioning": 2019,
                    "chp": "KW-JaNein.Ja",
                },
                {  # a block without a series
                    "id": "BNA0001",
                    "name": "KW-Name.BNA0001",
                    "blockCode": None,
                    "productionId": None,
                    "power": 50.0,
                    "resource": "KW-Energieträger.Steinkohle",
                    "status": "KW-Status.In Betrieb",
                    "commissioning": 1970,
                    "chp": "KW-JaNein.Nein",
                },
            ],
        }
    ],
}
TRANSLATIONS = {
    "KW-Name.P1": "Kraftwerk Eins",
    "KW-Name.SEE000000000001": "DT",
    "KW-Name.SEE000000000002": "GT",
    "KW-Land.Deutschland": "Deutschland",
}


def _chunk(start: int, values: list[float | None]) -> dict:
    """A weekly chunk as SMARD serves it.

    Args:
        start (int): Its first hour (epoch ms).
        values (list[float | None]): Its hourly values.

    Returns:
        dict: The chunk.
    """
    return {"series": [[start + i * HOUR, v] for i, v in enumerate(values)]}


class FakeSmard:
    """SMARD's JSON files, by URL, counting the requests."""

    def __init__(self, files: dict[str, dict]) -> None:
        """Initialize with the files besides the metadata and translations.

        Args:
            files (dict[str, dict]): Chart files, by URL.
        """
        self.files: dict[str, Any] = {
            smard.METADATA_URL: METADATA,
            smard.TRANSLATIONS_URL: TRANSLATIONS,
            **files,
        }
        self.requested: list[str] = []

    def __call__(self, url: str) -> Any:
        """Serve a file.

        Args:
            url (str): Its URL.

        Returns:
            Any: Its content.
        """
        self.requested.append(url)
        return self.files[url]


def _url(name: str) -> str:
    """The chart file's URL of the fake unit 1.

    Args:
        name (str): The file name.

    Returns:
        str: Its URL.
    """
    return f"{smard.CHART_URL.format(pid=1, region='50Hertz')}{name}"


@pytest.fixture
def fake() -> FakeSmard:
    """Two weekly chunks around 2025-03-01: values on the last and first hours.

    Returns:
        FakeSmard: The files.
    """
    week_1: list[float | None] = [None] * 168
    week_1[0] = 0.5  # 2025-02-23 23:00 UTC, i.e. in February
    week_1[-2:] = [1.0, 2.0]  # 2025-03-02 21:00 and 22:00 UTC, i.e. in March
    return FakeSmard(
        {
            _url("index_hour.json"): {"timestamps": [WEEK_1, WEEK_2]},
            _url(f"1_50Hertz_hour_{WEEK_1}.json"): _chunk(WEEK_1, week_1),
            _url(f"1_50Hertz_hour_{WEEK_2}.json"): _chunk(WEEK_2, [3.0, *[None] * 167]),
        }
    )


@pytest.fixture
def downloader(tmp_path: Path, fake: FakeSmard) -> Iterator[SmardDownloader]:
    """A SmardDownloader on the fake files.

    Args:
        tmp_path (Path): Path to the temporary directory.
        fake (FakeSmard): The files.

    Yields:
        SmardDownloader: The downloader.
    """
    with (
        patch.object(smard.requests, "Session", return_value=MagicMock()),
        patch.object(SmardDownloader, "_get_json", side_effect=fake),
    ):
        yield SmardDownloader(output_path=tmp_path, years=[2025], resume=False)


# ----------------------------------
# Tests - Initialization
# ----------------------------------
def test_units_with_series_and_german_names(downloader: SmardDownloader) -> None:
    """Happy path: blocks with a series, names translated, unknown keys shortened.

    Args:
        downloader (SmardDownloader): The downloader.
    """
    units = downloader.units
    assert units["block_id"].tolist() == ["SEE000000000001", "SEE000000000002"]
    assert units["unit_name"].tolist() == ["Kraftwerk Eins DT", "Kraftwerk Eins GT"]
    assert units["fuel"].tolist() == ["Wärme", "Erdgas"]  # no translation: key's end
    assert units[["lat", "lon"]].iloc[0].tolist() == [52.4, 13.3]


def test_metadata_structure_change_raises(tmp_path: Path) -> None:
    """Failure path: metadata without SMARD's keys stops the run.

    Args:
        tmp_path (Path): Path to the temporary directory.
    """
    fake = FakeSmard({smard.METADATA_URL: {"plants": [{"blocks": [{}]}]}})
    with (
        patch.object(smard.requests, "Session", return_value=MagicMock()),
        patch.object(SmardDownloader, "_get_json", side_effect=fake),
        pytest.raises(DataStructureError, match="structure change"),
    ):
        SmardDownloader(output_path=tmp_path, years=[2025], resume=False)


def test_unreachable_smard_raises(tmp_path: Path) -> None:
    """Failure path: an unreachable SMARD fails on initialization.

    Args:
        tmp_path (Path): Path to the temporary directory.
    """
    session = MagicMock()
    session.head.side_effect = requests.exceptions.ConnectionError("refused")
    with (
        patch.object(smard.requests, "Session", return_value=session),
        pytest.raises(ConnectionError, match="unreachable"),
    ):
        SmardDownloader(output_path=tmp_path, years=[2025], resume=False)


# ----------------------------------
# Tests - Downloading
# ----------------------------------
def test_month_holds_its_hours_of_every_chunk(
    downloader: SmardDownloader, fake: FakeSmard
) -> None:
    """Happy path: a month takes its hours from both chunks, without nulls.

    Week 1's last two hours are 2025-03-02 21:00 and 22:00 UTC, i.e. in March, its
    first in February, the others without values (null). Both blocks of the series get its values.

    Args:
        downloader (SmardDownloader): The downloader.
        fake (FakeSmard): The files.
    """
    df = downloader._get_task_data(DownloadTask(date="2025-03"))

    assert df.columns.tolist() == smard.RAW_COLS
    assert df.groupby("block_id")["value"].apply(list).to_dict() == {
        "SEE000000000001": [1.0, 2.0, 3.0],
        "SEE000000000002": [1.0, 2.0, 3.0],
    }
    assert df["timestamp"].iloc[0] == "2025-03-02T21:00:00+00:00"


def test_chunks_of_two_months_are_fetched_once(
    downloader: SmardDownloader, fake: FakeSmard
) -> None:
    """Happy path: the chunk spanning February and March is requested once.

    Args:
        downloader (SmardDownloader): The downloader.
        fake (FakeSmard): The files.
    """
    downloader._get_task_data(DownloadTask(date="2025-02"))
    downloader._get_task_data(DownloadTask(date="2025-03"))

    week_1 = _url(f"1_50Hertz_hour_{WEEK_1}.json")
    assert fake.requested.count(week_1) == 1
    assert fake.requested.count(_url("index_hour.json")) == 1


def test_month_without_values_raises(downloader: SmardDownloader) -> None:
    """Failure path: a month no unit has values in is missing data.

    Args:
        downloader (SmardDownloader): The downloader.
    """
    with pytest.raises(MissingDataError):
        downloader._get_task_data(DownloadTask(date="2025-05"))


def test_chunk_structure_change_raises(
    downloader: SmardDownloader, fake: FakeSmard
) -> None:
    """Failure path: a chunk that isn't [[ms, value], ...] stops the run.

    Args:
        downloader (SmardDownloader): The downloader.
        fake (FakeSmard): The files.
    """
    fake.files[_url(f"1_50Hertz_hour_{WEEK_2}.json")] = {"series": [[WEEK_2, "1.0"]]}
    with pytest.raises(DataStructureError, match="chunk structure"):
        downloader._get_task_data(DownloadTask(date="2025-03"))


def test_unpublished_months_are_not_downloaded(downloader: SmardDownloader) -> None:
    """Happy path: months ending within PUBLICATION_LAG are left for a later run.

    Args:
        downloader (SmardDownloader): The downloader.
    """
    downloader.today = pd.Timestamp("2025-03-10")
    with patch.object(downloader, "_threading_wrapper") as wrapper:
        downloader.download_data()

    dates = [c.args[0].date for c in wrapper.call_args_list]
    assert dates == ["2025-01"]  # February ended < 14 days ago


def test_refused_connections_are_waited_out(tmp_path: Path) -> None:
    """Happy and failure path: refusals are waited out, too many raise.

    Args:
        tmp_path (Path): Path to the temporary directory.
    """
    session = MagicMock()
    with (
        patch.object(smard.requests, "Session", return_value=session),
        patch.object(
            SmardDownloader,
            "_load_units",
            return_value=pd.DataFrame({"production_id": [1]}),
        ),
        patch.object(smard.time, "sleep") as sleep,
    ):
        dl = SmardDownloader(output_path=tmp_path, years=[2025], resume=False)
        ok = MagicMock(json=MagicMock(return_value={"a": 1}))
        refused = requests.exceptions.ConnectionError("refused")
        session.get.side_effect = [refused, ok]
        assert dl._get_json("url") == {"a": 1}
        assert smard.REFUSAL_WAIT in [c.args[0] for c in sleep.call_args_list]

        session.get.side_effect = [refused] * (smard.MAX_REFUSALS + 1)
        with pytest.raises(requests.exceptions.ConnectionError):
            dl._get_json("url")


def test_nothing_published_yet_downloads_nothing(downloader: SmardDownloader) -> None:
    """Happy path: a year whose months are all still unpublished starts no task.

    Args:
        downloader (SmardDownloader): The downloader.
    """
    downloader.today = pd.Timestamp("2025-01-10")
    with patch.object(downloader, "_threading_wrapper") as wrapper:
        downloader.download_data()
    wrapper.assert_not_called()


def test_metadata_values_that_arent_keys_stay(tmp_path: Path) -> None:
    """Happy path: a value that isn't a translation key (e.g. None) is kept as is.

    Args:
        tmp_path (Path): Path to the temporary directory.
    """
    metadata = copy.deepcopy(METADATA)
    metadata["plants"][0]["blocks"][0]["chp"] = None
    fake = FakeSmard({smard.METADATA_URL: metadata})
    with (
        patch.object(smard.requests, "Session", return_value=MagicMock()),
        patch.object(SmardDownloader, "_get_json", side_effect=fake),
    ):
        dl = SmardDownloader(output_path=tmp_path, years=[2025], resume=False)
    assert pd.isna(dl.units["chp"].iloc[0])
    assert dl.units["chp"].iloc[1] == "Ja"


def test_metadata_without_series_raises(tmp_path: Path) -> None:
    """Failure path: metadata without any block that has a series stops the run.

    Args:
        tmp_path (Path): Path to the temporary directory.
    """
    metadata = copy.deepcopy(METADATA)
    metadata["plants"][0]["blocks"] = metadata["plants"][0]["blocks"][2:]
    fake = FakeSmard({smard.METADATA_URL: metadata})
    with (
        patch.object(smard.requests, "Session", return_value=MagicMock()),
        patch.object(SmardDownloader, "_get_json", side_effect=fake),
        pytest.raises(DataStructureError, match="no unit with a series"),
    ):
        SmardDownloader(output_path=tmp_path, years=[2025], resume=False)


def test_index_structure_change_raises(
    downloader: SmardDownloader, fake: FakeSmard
) -> None:
    """Failure path: an index without SMARD's 'timestamps' stops the run.

    Args:
        downloader (SmardDownloader): The downloader.
        fake (FakeSmard): The files.
    """
    fake.files[_url("index_hour.json")] = {"stamps": []}
    with pytest.raises(DataStructureError, match="index structure"):
        downloader._get_task_data(DownloadTask(date="2025-03"))
