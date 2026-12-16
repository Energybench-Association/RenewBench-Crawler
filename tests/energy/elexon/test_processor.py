# tests/energy/elexon/test_processor.py
"""Tests for the Elexon processor's operator-specific steps (the shared ones: s. utils)."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from rbc.coordinates.mappings import SYSOP_CODE_COL
from rbc.energy.elexon.downloader import BM_UNITS_DIR
from rbc.energy.elexon.processor import ElexonProcessor
from rbc.energy.utils import processing
from rbc.utils.errors import DataStructureError, MissingDataError

BM_UNITS = pd.DataFrame(
    {
        "nationalGridBmUnit": ["ABRBO-1", "AG-AEDF01", "INTFR-1"],
        "elexonBmUnit": ["T_ABRBO-1", "2__ALOND001", "I_IFD-EDF1"],
        "eic": ["48W00000ABRBO-19", None, None],
        "fuelType": ["WIND", None, "INTFR"],
        "leadPartyName": ["Aberdeen Offshore Wind Farm", "EDF", "EDF"],
        "bmUnitType": ["T", "S", "I"],
        "bmUnitName": ["Aberdeen Offshore", "2__ALOND001", None],
        "generationCapacity": ["99.000", "0.000", "0.000"],
    }
)


def _make_proc(input_dir: Path, output_dir: Path) -> ElexonProcessor:
    """An Elexon processor without coordinate finding's resources, not publishing.

    Args:
        input_dir (Path): The raw data directory.
        output_dir (Path): The processed data directory.

    Returns:
        ElexonProcessor: The processor.
    """
    with patch.object(processing, "build_shared_resources", return_value=MagicMock()):
        return ElexonProcessor(
            input_dir=input_dir,
            resources_dir=Path(input_dir.parent, "resources"),
            output_dir=output_dir,
            release="v0.1.0",
            publish_cfg=MagicMock(),  # not publishing: never read
            publish=False,
        )


@pytest.fixture
def proc(tmp_path: Path) -> ElexonProcessor:
    """An Elexon processor with a BM unit list (an older one to be ignored).

    Args:
        tmp_path (Path): Pytest-provided temporary directory.

    Returns:
        ElexonProcessor: The processor.
    """
    raw = Path(tmp_path, "raw", "elexon")
    Path(raw, BM_UNITS_DIR).mkdir(parents=True)
    BM_UNITS.head(1).to_csv(Path(raw, BM_UNITS_DIR, "bmunits_2025-01-01.csv"))
    BM_UNITS.to_csv(Path(raw, BM_UNITS_DIR, "bmunits_2026-12-15.csv"), index=False)
    return _make_proc(raw, Path(tmp_path, "processed", "elexon"))


def _rows(day: str, periods: list[int], ends: list[str], runs=None) -> pd.DataFrame:
    """A raw CSV's rows as the hooks get them (layout names, with "id").

    Args:
        day (str): The rows' settlement day.
        periods (list[int]): The rows' settlement periods.
        ends (list[str]): The rows' 'halfHourEndTime' (UTC).
        runs (list[str] | None, optional): The rows' run types. Defaults to all "RF".

    Returns:
        pd.DataFrame: The rows, 1.5 MWh each.
    """
    return pd.DataFrame(
        {
            "id": "elexon-t-a-1",
            "settlementDate": day,
            "settlementPeriod": periods,
            "halfHourEndTime": ends,
            "settlementRunType": runs or ["RF"] * len(periods),
            "value": 1.5,
        }
    )


# ----------------------------------
# Tests: BM unit list
# ----------------------------------
def test_latest_bm_unit_list_is_loaded(proc: ElexonProcessor) -> None:
    """Happy path: the latest list is loaded, indexed by the Elexon ID.

    Args:
        proc (ElexonProcessor): The processor.
    """
    assert proc.df_bm_units.index.tolist() == BM_UNITS["elexonBmUnit"].tolist()


def test_missing_bm_unit_list_raises(tmp_path: Path) -> None:
    """Failure path: without a downloaded list, processing can't start.

    Args:
        tmp_path (Path): Pytest-provided temporary directory.
    """
    with pytest.raises(MissingDataError, match="BM unit list"):
        _make_proc(Path(tmp_path, "raw", "elexon"), tmp_path)


def test_bm_unit_list_missing_columns_raises(tmp_path: Path) -> None:
    """Failure path: a list without a column the processor uses can't be loaded.

    Args:
        tmp_path (Path): Pytest-provided temporary directory.
    """
    raw = Path(tmp_path, "raw", "elexon")
    Path(raw, BM_UNITS_DIR).mkdir(parents=True)
    path = Path(raw, BM_UNITS_DIR, "bmunits_2026-12-15.csv")
    BM_UNITS.drop(columns=["fuelType"]).to_csv(path, index=False)
    with pytest.raises(DataStructureError, match="fuelType"):
        _make_proc(raw, tmp_path)


def test_names_and_fuels_to_match_by(proc: ElexonProcessor) -> None:
    """Happy path: the list's name, else National Grid's ID, else Elexon's ID.

    Args:
        proc (ElexonProcessor): The processor.
    """
    df = pd.DataFrame(
        {
            "bmUnit": ["T_ABRBO-1", "I_IFD-EDF1", "C_OLD"],
            "nationalGridBmUnitId": ["ABRBO-1", "IFD-EDF1", None],
        }
    )
    out = proc._get_own_coordinates(df)
    assert out["nationalGridBmUnitId"].tolist() == [
        "Aberdeen Offshore",
        "IFD-EDF1",
        "C_OLD",
    ]
    assert out["fuelType"].tolist()[:2] == ["WIND", "INTFR"]
    assert pd.isna(out["fuelType"].iloc[2])


# ----------------------------------
# Tests: raw files
# ----------------------------------
def test_non_final_runs_are_kept_out_for_review(proc: ElexonProcessor) -> None:
    """Happy and failure path: non-final runs go to review, unknown runs raise.

    Args:
        proc (ElexonProcessor): The processor.
    """
    ends = ["2024-12-01T00:30:00", "2024-12-01T01:00:00"]
    df = _rows("2024-12-01", [1, 2], ends, runs=["DF", "R3"])
    out, review = proc._clean_file(df, "2024-12-01")
    assert out["settlementRunType"].tolist() == ["DF"]
    assert review["non_final_run_rows"]["settlementRunType"].tolist() == ["R3"]

    df.loc[1, "settlementRunType"] = "XX"
    with pytest.raises(DataStructureError, match="XX"):
        proc._clean_file(df, "2024-12-01")


@pytest.mark.parametrize(
    "day, periods, ends, starts",
    [
        # autumn DST change: 50 periods, the first one starts 23:00 UTC the day before
        (
            "2024-10-27",
            [1, 4, 50],
            ["2024-10-26T23:30:00", "2024-10-27T01:00:00", "2024-10-28T00:00:00"],
            ["2024-10-26 23:00", "2024-10-27 00:30", "2024-10-27 23:30"],
        ),
        # spring DST change: 46 periods
        (
            "2024-03-31",
            [1, 46],
            ["2024-03-31T00:30:00", "2024-03-31T23:00:00"],
            ["2024-03-31 00:00", "2024-03-31 22:30"],
        ),
    ],
)
def test_half_hours_to_utc_start_and_mw(
    proc: ElexonProcessor,
    day: str,
    periods: list[int],
    ends: list[str],
    starts: list[str],
) -> None:
    """Happy path: the UTC start of each half-hour, and MWh doubled into MW.

    Args:
        proc (ElexonProcessor): The processor.
        day (str): The settlement day.
        periods (list[int]): The rows' settlement periods.
        ends (list[str]): The rows' 'halfHourEndTime' (UTC).
        starts (list[str]): The expected UTC starts.
    """
    out, review = proc._prepare_for_zarr(_rows(day, periods, ends), day)

    assert out.columns.tolist() == ["id", "timestamp", "value"]
    assert out["timestamp"].tolist() == [pd.Timestamp(s, tz="UTC") for s in starts]
    assert out["value"].tolist() == [3.0] * len(periods)
    assert review == {}


@pytest.mark.parametrize(
    "rows, match",
    [
        (_rows("2024-12-02", [1], ["2024-12-02T00:30:00"]), "outside the day"),
        (_rows("2024-12-01", [2], ["2024-12-01T00:30:00"]), "don't match"),
    ],
)
def test_rows_that_cant_be_placed_raise(
    proc: ElexonProcessor, rows: pd.DataFrame, match: str
) -> None:
    """Failure path: other days' rows and end times off their period raise.

    Args:
        proc (ElexonProcessor): The processor.
        rows (pd.DataFrame): The raw rows.
        match (str): The expected error message part.
    """
    with pytest.raises(DataStructureError, match=match):
        proc._prepare_for_zarr(rows, "2024-12-01")


# ----------------------------------
# Tests: STAC fields
# ----------------------------------
def test_stac_fields_from_bm_unit_list(proc: ElexonProcessor) -> None:
    """Happy path: types, fuels, operator, capacity and IDs come from the list.

    Args:
        proc (ElexonProcessor): The processor.
    """
    codes = ["T_ABRBO-1", "2__ALOND001", "I_IFD-EDF1", "C_OLD"]
    ids = ["elexon-t-abrbo-1", "elexon-2-alond001", "elexon-i-ifd-edf1", "elexon-c-old"]
    df_ege_locators = pd.DataFrame(
        {"id": ids, SYSOP_CODE_COL: codes, "entity_name": codes}
    )

    out = proc._get_stac_fields(
        df_ege_locators, pd.DataFrame(), pd.Series(dtype=object), pd.Series(dtype=float)
    )

    assert out["entity_type"].tolist()[:3] == ["unit", "portfolio", "unknown"]
    assert out["measurement_type"].tolist()[:3] == ["net_output", "unknown", "unknown"]
    assert out[["entity_type", "measurement_type"]].iloc[3].isna().all()  # defaults
    assert out["fuel_type"].tolist() == ["wind", "unknown", "unknown", "unknown"]
    assert out.loc["elexon-t-abrbo-1", "generation_capacity"] == 99.0
    assert out.loc["elexon-t-abrbo-1", "operator"] == "Aberdeen Offshore Wind Farm"

    own = proc._get_own_ids(df_ege_locators.merge(out, left_on="id", right_index=True))
    assert own["elexon"].tolist() == codes
    assert own["eic"].iloc[0] == "48W00000ABRBO-19"
    assert own["national_grid"].tolist()[:3] == ["ABRBO-1", "AG-AEDF01", "INTFR-1"]


def test_unmapped_bm_unit_type_or_fuel_raises(proc: ElexonProcessor) -> None:
    """Failure path: a new BM unit type or fuel type stops processing.

    Args:
        proc (ElexonProcessor): The processor.
    """
    df_ege_locators = pd.DataFrame(
        {"id": ["elexon-t-abrbo-1"], SYSOP_CODE_COL: ["T_ABRBO-1"]}
    )
    empty = (pd.DataFrame(), pd.Series(dtype=object), pd.Series(dtype=float))

    proc.df_bm_units.loc["T_ABRBO-1", "fuelType"] = "FUSION"
    with pytest.raises(DataStructureError, match="FUSION"):
        proc._get_stac_fields(df_ege_locators, *empty)

    proc.df_bm_units.loc["T_ABRBO-1", ["fuelType", "bm_unit_type"]] = ["WIND", "Z"]
    with pytest.raises(DataStructureError, match="'Z'"):
        proc._get_stac_fields(df_ege_locators, *empty)
