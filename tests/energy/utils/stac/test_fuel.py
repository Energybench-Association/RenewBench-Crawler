# tests/energy/utils/stac/test_fuel.py
"""Tests for the energy extension's fuel fields."""

import pandas as pd
import pytest

from rbc.energy.utils.stac.fuel import CitedFuels, Fuel, FuelTypeDefiner
from rbc.publish.providers import Link
from rbc.utils.errors import DataStructureError


@pytest.mark.parametrize(
    "fuels, expected",
    [
        ([("coal", None)], ("coal", None, None)),
        ([("hydro", "reservoir")], ("hydro", ["reservoir"], None)),
        ([("gas", "lng"), ("gas", None)], ("gas", ["lng"], None)),
        ([("gas", "lpg"), ("gas", "lng")], ("gas", ["lng", "lpg"], None)),
        ([("coal", None), ("oil", None)], ("hybrid", None, ["coal", "oil"])),
        (
            [("gas", "lng"), ("oil", "diesel"), ("gas", None)],
            ("hybrid", ["diesel", "lng"], ["gas", "oil"]),
        ),
    ],
)
def test_combine(fuels: list[tuple], expected: tuple) -> None:
    """Happy path: one fuel type is the EGE's, several make a hybrid listing them.

    The subtypes are all of its fuels' (also a hybrid's), none if none has one.

    Args:
        fuels (list[tuple]): An EGE's STAC (fuel_type, fuel_subtype) rows.
        expected (tuple): Its expected fuel_type, fuel_subtype, hybrid_fuel_types.
    """
    df = pd.DataFrame(
        [("a", *f) for f in fuels], columns=["id", "fuel_type", "fuel_subtype"]
    )
    out = FuelTypeDefiner._combine(df)
    assert tuple(out.loc["a"]) == expected


@pytest.mark.parametrize(
    "fuel_type, subtype",
    [("solar", "wind"), ("sunshine", None)],
    ids=["subtype_of_another_type", "unknown_type"],
)
def test_fuel_outside_the_vocabulary_raises(
    fuel_type: str, subtype: str | None
) -> None:
    """Failure path: a fuel not in FUELS raises on creation, so a typo fails on import.

    Args:
        fuel_type (str): The fuel type.
        subtype (str | None): Its subtype.
    """
    with pytest.raises(ValueError, match="isn't a fuel in FUELS"):
        Fuel(fuel_type, subtype)


def test_cited_fuels_need_a_link() -> None:
    """Failure path: a manually defined fuel without a source page raises on creation."""
    with pytest.raises(ValueError, match="needs a link"):
        CitedFuels(Fuel("coal"), links=[])


CITED = [Link("GEM", title="Plant A", url="https://www.gem.wiki/A")]
DEFINER = FuelTypeDefiner(
    fuels={
        ("Térmica", "Carbón"): Fuel("coal"),
        ("Térmica", "Diésel"): Fuel("oil", "diesel"),
        ("Eólica", None): Fuel("wind"),
        ("Solar", None): Fuel("solar", "pv"),
    },
    fuels_per_ege={
        ("Térmica", "Cogeneración"): {"op-1": CitedFuels(Fuel("biomass", "chp"), CITED)}
    },
)


def _rows(*rows: tuple[str, str, str | None]) -> pd.DataFrame:
    """An operator's EGE rows with their reported fuels.

    Args:
        *rows (tuple[str, str, str | None]): Each row's ID, fuel type and subtype.

    Returns:
        pd.DataFrame: The rows with "id", "fuel_type" and "fuel_subtype".
    """
    return pd.DataFrame(rows, columns=["id", "fuel_type", "fuel_subtype"])


@pytest.mark.parametrize("per_ege", [False, True])
def test_fuel_burning_several_makes_a_hybrid(per_ege: bool) -> None:
    """Happy path: one reported fuel mapped to several STAC fuels (co-firing) = hybrid.

    Same for a fuel mapped for all EGEs reporting it and one mapped for one EGE only.
    """
    hybrid = (Fuel("coal"), Fuel("gas"))
    definer = (
        FuelTypeDefiner({}, {("DUAL FUEL", None): {"op-1": CitedFuels(hybrid, CITED)}})
        if per_ege
        else FuelTypeDefiner({("DUAL FUEL", None): hybrid})
    )
    out = definer.map(_rows(("op-1", "DUAL FUEL", None)))
    links = CITED if per_ege else None
    assert out.loc["op-1"].tolist() == ["hybrid", None, ["coal", "gas"], links]


def test_fuel_definer_maps_spellings_hybrids_and_per_ege_fuels() -> None:
    """Happy path: spellings map alike, two fuel types make a hybrid, an EGE its own."""
    out = DEFINER.map(
        _rows(
            ("op-5", "TERMICA", "carbon"),
            ("op-5", "Térmica", "Carbón"),  # the same fuel again: once
            ("op-6", "Térmica", "Carbón"),  # configurations with two fuels: a hybrid
            ("op-6", "Térmica", "Diésel"),
            ("op-7", "Eólica", None),  # a wind and a solar configuration: a hybrid
            ("op-7", "Solar", None),
            ("op-1", "Térmica", "Cogeneración"),
        )
    )
    assert out.fillna("-").to_dict(orient="index") == {
        "op-1": {
            "fuel_type": "biomass",
            "fuel_subtype": ["chp"],
            "hybrid_fuel_types": "-",
            "fuel_links": CITED,
        },
        "op-5": {
            "fuel_type": "coal",
            "fuel_subtype": "-",
            "hybrid_fuel_types": "-",
            "fuel_links": "-",
        },
        "op-6": {
            "fuel_type": "hybrid",
            "fuel_subtype": ["diesel"],
            "hybrid_fuel_types": ["coal", "oil"],
            "fuel_links": "-",
        },
        "op-7": {
            "fuel_type": "hybrid",
            "fuel_subtype": ["pv"],
            "hybrid_fuel_types": ["solar", "wind"],
            "fuel_links": "-",
        },
    }


def test_fuel_definer_raises_listing_all_unknown_fuels() -> None:
    """Failure path: unmapped fuels and EGEs lacking their own raise, all listed."""
    rows = _rows(
        ("op-5", "Mareomotriz", None),
        ("op-6", "Nuclear", "PWR"),
        ("op-9", "Térmica", "Cogeneración"),
    )
    with pytest.raises(DataStructureError) as error:
        DEFINER.map(rows)
    assert all(v in str(error.value) for v in ("Mareomotriz", "PWR", "op-9"))
