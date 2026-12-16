# tests/energy/rte/test_downloader.py
"""Tests for RTE energy data downloader."""

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
import requests

from rbc.energy.rte import RteDownloader
from rbc.energy.rte import downloader as rte
from rbc.energy.utils.downloading import DownloadTask
from rbc.utils.errors import (
    DataStructureError,
    InvalidError,
    MissingDataError,
    RateLimitError,
)

KEY = "c2VjcmV0LWlkOnNlY3JldC12YWx1ZQ=="  # base64 of a made-up 'id:secret'
TOKEN = {"access_token": "token-1", "token_type": "Bearer", "expires_in": 3600}


def _response(status: int, body: Any = None) -> MagicMock:
    """A `requests.Response` stand-in.

    Args:
        status (int): Its HTTP status code.
        body (Any, optional): Its JSON body. Defaults to None.

    Returns:
        MagicMock: The response.
    """
    response = MagicMock(status_code=status, ok=status < 400, text=str(body))
    response.json.return_value = body
    if status >= 400:
        error = requests.exceptions.HTTPError(response=response)
        response.raise_for_status.side_effect = error
    return response


def _answer(*units: tuple[str, str, list[tuple[str, str, float]]]) -> dict:
    """An answer of `actual_generations_per_unit` as RTE serves it.

    Args:
        units (tuple): Per unit its EIC code, production type and values (start, end,
            value).

    Returns:
        dict: The answer.
    """
    return {
        "actual_generations_per_unit": [
            {
                "start_date": "2025-10-01T00:00:00+02:00",
                "end_date": "2025-10-08T00:00:00+02:00",
                "unit": {"eic_code": eic, "name": f"UNIT {eic}", "production_type": t},
                "values": [
                    {"start_date": s, "end_date": e, "updated_date": e, "value": v}
                    for s, e, v in values
                ],
            }
            for eic, t, values in units
        ]
    }


@pytest.fixture
def session() -> MagicMock:
    """RTE's API: tokens on POST, empty answers on GET (tests change them).

    Returns:
        MagicMock: The session.
    """
    session = MagicMock()
    session.post.return_value = _response(200, TOKEN)
    session.get.return_value = _response(200, {"actual_generations_per_unit": []})
    return session


@pytest.fixture
def dl(tmp_path: Path, session: MagicMock) -> RteDownloader:
    """An RTE downloader on the fake session, for 2025.

    Args:
        tmp_path (Path): Pytest-provided temporary directory.
        session (MagicMock): The fake session.

    Returns:
        RteDownloader: The downloader.
    """
    with patch.object(rte.requests, "Session", return_value=session):
        return RteDownloader(api_key=KEY, output_path=tmp_path, years=[2025])


# ----------------------------------
# Tests: access
# ----------------------------------
def test_init_gets_a_token_with_the_key(dl: RteDownloader, session: MagicMock) -> None:
    """Happy path: the key is sent as Basic auth and the token kept.

    Args:
        dl (RteDownloader): The downloader.
        session (MagicMock): The fake session.
    """
    headers = session.post.call_args.kwargs["headers"]
    assert session.post.call_args.args == (rte.TOKEN_URL,)
    assert headers["Authorization"] == f"Basic {KEY}"
    assert dl._get_token() == "token-1"
    assert session.post.call_count == 1  # still valid: no new one


def test_init_refused_key_raises_without_the_key(
    tmp_path: Path, session: MagicMock
) -> None:
    """Failure path: a refused key stops at once, naming RTE's error, not the key.

    Args:
        tmp_path (Path): Pytest-provided temporary directory.
        session (MagicMock): The fake session.
    """
    session.post.return_value = _response(
        401, {"error": "invalid_client", "error_description": "Bad credentials"}
    )
    with patch.object(rte.requests, "Session", return_value=session):
        with pytest.raises(ConnectionError, match="invalid_client") as error:
            RteDownloader(api_key=KEY, output_path=tmp_path, years=[2025])
    assert KEY not in str(error.value)


def test_token_is_renewed_before_it_expires(
    dl: RteDownloader, session: MagicMock
) -> None:
    """Happy path: a token about to expire is replaced before the request.

    Args:
        dl (RteDownloader): The downloader.
        session (MagicMock): The fake session.
    """
    dl._token_expiry -= 3600 - rte.TOKEN_MARGIN + 1
    session.post.return_value = _response(200, {**TOKEN, "access_token": "token-2"})
    assert dl._get_token() == "token-2"


def test_refused_token_is_renewed_once(dl: RteDownloader, session: MagicMock) -> None:
    """Happy path: a 401 on data gets a new token and the request is sent again.

    Args:
        dl (RteDownloader): The downloader.
        session (MagicMock): The fake session.
    """
    ok = _response(200, _answer())
    session.get.side_effect = [_response(401), ok]
    session.post.return_value = _response(200, {**TOKEN, "access_token": "token-2"})

    assert dl._get_json({}) == ok.json.return_value
    auth = [c.kwargs["headers"]["Authorization"] for c in session.get.call_args_list]
    assert auth == ["Bearer token-1", "Bearer token-2"]


def test_rejected_request_stops_the_run(dl: RteDownloader, session: MagicMock) -> None:
    """Failure path: RTE's 400 (e.g. a span too long) is a bug, so it raises InvalidError.

    Args:
        dl (RteDownloader): The downloader.
        session (MagicMock): The fake session.
    """
    session.get.return_value = _response(
        400,
        {"error": "ACTUALGEN_PERUNIT_F03", "error_description": "Too long a period."},
    )
    with pytest.raises(InvalidError, match="ACTUALGEN_PERUNIT_F03: Too long"):
        dl._get_json({"start_date": "a", "end_date": "b"})


def test_forbidden_is_sent_again_then_stops_the_run(
    dl: RteDownloader, session: MagicMock
) -> None:
    """Happy and failure path: a 403 is sent again; one that persists stops the run.

    RTE answered 403 now and then for valid requests (fine when sent again), so the
    month isn't skipped for good as the base class would.

    Args:
        dl (RteDownloader): The downloader.
        session (MagicMock): The fake session.
    """
    ok = _response(200, _answer())
    session.get.side_effect = [_response(403), _response(403), ok]
    with patch.object(rte.time, "sleep") as sleep:
        assert dl._get_json({}) == ok.json.return_value
    assert [c.args[0] for c in sleep.call_args_list] == list(rte.FORBIDDEN_WAITS[:2])

    session.get.side_effect = None
    session.get.return_value = _response(403)
    with patch.object(rte.time, "sleep"), pytest.raises(RateLimitError, match="403"):
        dl._get_json({})
    assert session.get.call_count == 3 + len(rte.FORBIDDEN_WAITS) + 1


def test_other_errors_go_to_the_base_class(
    dl: RteDownloader, session: MagicMock
) -> None:
    """Failure path: other failures raise HTTPError, for the base class to retry/skip.

    Args:
        dl (RteDownloader): The downloader.
        session (MagicMock): The fake session.
    """
    session.get.return_value = _response(503)
    with pytest.raises(requests.exceptions.HTTPError):
        dl._get_json({})


# ----------------------------------
# Tests: spans and months
# ----------------------------------
def test_spans_are_local_days_of_at_most_a_week() -> None:
    """Happy path: a month's spans run midnight to midnight, local, over a DST change.

    On 2025-10-26, French clocks went back from 03:00 (UTC+2) to 02:00 (UTC+1).
    """
    assert rte._get_spans("2025-10") == [
        ("2025-10-01T00:00:00+02:00", "2025-10-08T00:00:00+02:00"),
        ("2025-10-08T00:00:00+02:00", "2025-10-15T00:00:00+02:00"),
        ("2025-10-15T00:00:00+02:00", "2025-10-22T00:00:00+02:00"),
        ("2025-10-22T00:00:00+02:00", "2025-10-29T00:00:00+01:00"),
        ("2025-10-29T00:00:00+01:00", "2025-11-01T00:00:00+01:00"),
    ]
    assert rte._get_spans("2026-02")[-1] == (
        "2026-02-22T00:00:00+01:00",
        "2026-03-01T00:00:00+01:00",
    )


def test_only_months_past_the_publication_lag_are_downloaded(
    dl: RteDownloader,
) -> None:
    """Happy path: months that ended less than 6 months ago are left for later.

    Args:
        dl (RteDownloader): The downloader.
    """
    dl.today = pd.Timestamp("2025-08-15 12:00")
    with patch.object(dl, "_threading_wrapper") as run:
        dl.download_data()
    months = [c.args[0].date for c in run.call_args_list]
    assert months == [
        "2025-01"
    ]  # ended 2025-02-01; February only on 03-01 (< 6 months)


# ----------------------------------
# Tests: data
# ----------------------------------
def test_month_is_one_row_per_unit_and_hour(
    dl: RteDownloader, session: MagicMock
) -> None:
    """Happy path: every span's units and hours, as RTE reports them, sorted.

    Args:
        dl (RteDownloader): The downloader.
        session (MagicMock): The fake session.
    """
    first = _answer(
        (
            "17W2",
            "NUCLEAR",
            [("2025-10-01T00:00:00+02:00", "2025-10-01T01:00:00+02:00", 900)],
        ),
        (
            "17W1",
            "SOLAR",
            [("2025-10-01T00:00:00+02:00", "2025-10-01T01:00:00+02:00", -1.5)],
        ),
    )
    last = _answer(
        (
            "17W1",
            "SOLAR",
            [("2025-10-31T23:00:00+01:00", "2025-11-01T00:00:00+01:00", 2)],
        )
    )
    empty = _answer()
    session.get.side_effect = [
        _response(200, a) for a in (first, empty, empty, empty, last)
    ]

    df = dl._get_task_data(DownloadTask(date="2025-10"))

    assert df.columns.tolist() == rte.RAW_COLS
    assert df[
        ["eic_code", "production_type", "start_date", "value"]
    ].values.tolist() == [
        ["17W1", "SOLAR", "2025-10-01T00:00:00+02:00", -1.5],
        ["17W1", "SOLAR", "2025-10-31T23:00:00+01:00", 2],
        ["17W2", "NUCLEAR", "2025-10-01T00:00:00+02:00", 900],
    ]
    params = [c.kwargs["params"] for c in session.get.call_args_list]
    assert [(p["start_date"], p["end_date"]) for p in params] == rte._get_spans(
        "2025-10"
    )


def test_month_without_values_is_missing(dl: RteDownloader) -> None:
    """Failure path: a month no unit has a value in (e.g. before 2011-12-13).

    Args:
        dl (RteDownloader): The downloader.
    """
    with pytest.raises(MissingDataError):
        dl._get_task_data(DownloadTask(date="2011-11"))


def test_unknown_answer_structure_raises() -> None:
    """Failure path: an answer RTE changed the structure of stops the run."""
    answer = _answer(("17W1", "SOLAR", [("a", "b", 1)]))
    del answer["actual_generations_per_unit"][0]["unit"]["production_type"]
    with pytest.raises(DataStructureError, match="production_type"):
        rte._flatten(answer, "2025-10")
