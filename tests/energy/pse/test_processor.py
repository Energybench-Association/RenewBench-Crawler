# tests/energy/pse/test_processor.py
"""Tests for the PSE processor's operator-specific steps (the shared ones: s. utils)."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from rbc.energy.pse.processor import PseProcessor
from rbc.energy.utils import processing
from rbc.utils.errors import DataStructureError


@pytest.fixture
def proc(tmp_path: Path) -> PseProcessor:
    """A PSE processor without coordinate finding's resources, not publishing.

    Args:
        tmp_path (Path): Pytest-provided temporary directory.

    Returns:
        PseProcessor: The processor.
    """
    with patch.object(processing, "build_shared_resources", return_value=MagicMock()):
        return PseProcessor(
            input_dir=Path(tmp_path, "raw", "pse"),
            resources_dir=Path(tmp_path, "resources"),
            output_dir=Path(tmp_path, "processed", "pse"),
            release="v0.1.0",
            publish_cfg=MagicMock(),  # not publishing: never read
            publish=False,
        )


def _legacy_rows(day: str, hours: list[str]) -> pd.DataFrame:
    """A legacy raw CSV's rows of one unit (1 MW each), as `_prepare_for_zarr` gets them.

    Args:
        day (str): The local day, e.g. '2023-10-29'.
        hours (list[str]): The rows' hour columns, e.g. ["1", "2", "2A"].

    Returns:
        pd.DataFrame: The rows.
    """
    return pd.DataFrame(
        {"id": "pse-a", "business_date": day, "hour": hours, "value": 1.0}
    )


# ----------------------------------
# Tests: raw files
# ----------------------------------
def test_pumping_rows_get_their_own_ege(proc: PseProcessor) -> None:
    """Happy path: a unit's pumping is an EGE of its own; underscores stay in IDs.

    Args:
        proc (PseProcessor): The processor.
    """
    df = pd.DataFrame(
        {
            "resource_code": ["ZRN_4-01", "ZRN_4-01", "ZRN 4-01", "POL 2-02"],
            "power_plant": ["Żarnowiec", "Żarnowiec", "Żarnowiec", "Połaniec"],
            "operating_mode": ["Generacja", "Pobór", "Pompowanie", "Generacja"],
        }
    )
    out, review = proc._clean_file(df, "2025-01-01")

    assert out["id"].tolist() == [
        "pse-zrn_4-01",
        "pse-zrn_4-01-pumping",
        "pse-zrn-4-01-pumping",  # legacy spelling: another code, another EGE
        "pse-pol-2-02",
    ]
    assert review == {}


def test_unknown_or_missing_mode_raises(proc: PseProcessor) -> None:
    """Failure path: a mode the processor doesn't know stops processing.

    Args:
        proc (PseProcessor): The processor.
    """
    df = pd.DataFrame(
        {
            "resource_code": ["A", "B", "C"],
            "power_plant": ["X", "X", "X"],
            "operating_mode": ["Generacja", "Magazynowanie", None],
        }
    )
    with pytest.raises(DataStructureError, match=r"\['<missing>', 'Magazynowanie'\]"):
        proc._clean_file(df, "2025-01-01")


def test_api_interval_ends_become_starts(proc: PseProcessor) -> None:
    """Happy path: gen-jw's UTC interval ends are the 15-minute intervals' starts.

    Local 00:00-00:15 on 2025-01-01 (UTC+1) ends at 23:15 UTC the day before.

    Args:
        proc (PseProcessor): The processor.
    """
    df = pd.DataFrame(
        {
            "id": "pse-a",
            "business_date": "2025-01-01",
            "dtime_utc": ["2024-12-31 23:15:00", "2025-01-01 23:00:00"],
            "value": [1.0, None],
        }
    )
    out, _ = proc._prepare_for_zarr(df, "2025-01-01")

    assert out["timestamp"].tolist() == [
        pd.Timestamp("2024-12-31 23:00", tz="UTC"),
        pd.Timestamp("2025-01-01 22:45", tz="UTC"),
    ]
    assert out["value"].isna().tolist() == [False, True]  # missing stays missing


@pytest.mark.parametrize(
    "day, hours, first, last",
    [
        # clocks back: 25 hours, "2A" after "2"
        (
            "2023-10-29",
            ["1", "2", "2A", "3", "24"],
            "2023-10-28 22:00",
            "2023-10-29 22:00",
        ),
        # clocks forward: 23 hours, "2" empty and left out
        ("2023-03-26", ["1", "3", "24"], "2023-03-25 23:00", "2023-03-26 21:00"),
        ("2024-01-01", ["1", "24"], "2023-12-31 23:00", "2024-01-01 22:00"),
    ],
)
def test_legacy_hours_in_time_order(
    proc: PseProcessor, day: str, hours: list[str], first: str, last: str
) -> None:
    """Happy path: the legacy report's hour columns are the day's hours in time order.

    Args:
        proc (PseProcessor): The processor.
        day (str): The local day.
        hours (list[str]): The rows' hour columns.
        first (str): The first hour's start in UTC.
        last (str): The last hour's start in UTC.
    """
    df = _legacy_rows(day, hours)
    if day == "2023-03-26":  # the empty "2" of the day the clocks skip an hour
        df = pd.concat([df, _legacy_rows(day, ["2"]).assign(value=float("nan"))])

    out, _ = proc._prepare_for_zarr(df, day)

    assert len(out) == len(hours)
    assert out["timestamp"].min() == pd.Timestamp(first, tz="UTC")
    assert out["timestamp"].max() == pd.Timestamp(last, tz="UTC")


@pytest.mark.parametrize(
    "day, hours, value, match",
    [
        ("2024-01-01", ["2A"], 1.0, "don't exist"),  # "2A" on a 24-hour day
        ("2023-03-26", ["2"], 1.0, "skip on"),  # a value in the skipped hour
        ("2024-01-02", ["1"], 1.0, "other than the file's day"),
    ],
)
def test_legacy_hours_that_cant_be_placed_raise(
    proc: PseProcessor, day: str, hours: list[str], value: float, match: str
) -> None:
    """Failure path: hours not of the day, or values in a skipped hour, raise.

    Args:
        proc (PseProcessor): The processor.
        day (str): The rows' local day.
        hours (list[str]): The rows' hour columns.
        value (float): The rows' value.
        match (str): The expected error message part.
    """
    df = _legacy_rows(day, hours).assign(value=value)
    with pytest.raises(DataStructureError, match=match):
        proc._prepare_for_zarr(df, "2024-01-01" if day == "2024-01-02" else day)


# ----------------------------------
# Tests: STAC fields
# ----------------------------------
@pytest.mark.parametrize(
    "run, measurement", [("15min", "net_output"), ("1h", "gross_output")]
)
def test_stac_fields_per_unit(proc: PseProcessor, run: str, measurement: str) -> None:
    """Happy path: units of a plant, named by plant and code, measured as per report.

    Args:
        proc (PseProcessor): The processor.
        run (str): The run (report) processed.
        measurement (str): Its measurement type.
    """
    proc.run_name = run
    df_ege_locators = pd.DataFrame(
        {
            "id": ["pse-zrn_4-01", "pse-zrn_4-01-pumping"],
            "entity_name": ["Żarnowiec", "Żarnowiec"],
            "sysop.code": ["ZRN_4-01", "ZRN_4-01 pumping"],
        }
    )
    out = proc._get_stac_fields(
        df_ege_locators, pd.DataFrame(), pd.Series(dtype=object), pd.Series(dtype=float)
    )

    assert out["entity_name"].tolist() == [
        "Żarnowiec ZRN_4-01",
        "Żarnowiec ZRN_4-01 (pumping)",
    ]
    assert out["facility_name"].unique().tolist() == ["Żarnowiec"]
    assert out["fuel_type"].unique().tolist() == ["unknown"]
    assert out["measurement_type"].unique().tolist() == [measurement]
    assert proc._get_own_ids(df_ege_locators)["pse"].tolist() == ["ZRN_4-01"] * 2


def test_pumping_eges_added_for_coordinate_finding(proc: PseProcessor) -> None:
    """Happy path: a unit that pumps gets a second EGE row before coordinate finding.

    Args:
        proc (PseProcessor): The processor.
    """
    proc.pumping_codes = {"ZRN_4-01"}
    df = pd.DataFrame(
        {"resource_code": ["ZRN_4-01", "BEL 2-02"], "power_plant": ["Ż", "B"]}
    )
    out = proc._get_own_coordinates(df)
    assert out["resource_code"].tolist() == ["ZRN_4-01", "BEL 2-02", "ZRN_4-01 pumping"]
