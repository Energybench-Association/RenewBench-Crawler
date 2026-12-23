# tests/publish/test_providers.py
"""Tests for the STAC providers and links."""

import pytest

from rbc.publish.providers import ENERGYBENCH, GEM, Link, Provider


def test_provider_as_stac() -> None:
    """Happy path: the description gives use and license, and is left out without."""
    assert GEM.to_stac() == {
        "name": "Global Energy Monitor (GEM)",
        "roles": ["producer"],
        "url": "https://globalenergymonitor.org",
        "description": f"Location\nLicense: {GEM.license}",
    }
    assert "description" not in ENERGYBENCH.to_stac()


def test_unknown_role_raises() -> None:
    """Failure path: a role STAC doesn't define raises on creation (so on import)."""
    with pytest.raises(ValueError, match="roles STAC doesn't define"):
        Provider("Operator", "https://example.org", roles=("publisher",))


@pytest.mark.parametrize(
    "viewed, title",
    [
        ("2026-12-23", "Fuel type: GEM - Plant A (viewed 2026-12-23)"),
        (None, "Fuel type: GEM - Plant A"),
    ],
)
def test_link_as_stac(viewed: str | None, title: str) -> None:
    """Happy path: the link's title says what for, whose page, and when viewed if given.

    Args:
        viewed (str | None): The day the page was viewed.
        title (str): The expected title.
    """
    link = Link("GEM", title="Plant A", url="https://www.gem.wiki/A", viewed=viewed)
    assert link.to_stac("Fuel type") == {
        "rel": "via",
        "href": "https://www.gem.wiki/A",
        "title": title,
    }
