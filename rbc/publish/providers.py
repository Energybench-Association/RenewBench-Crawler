"""PROVIDERS AND LINKS.

What the datasets credit in STAC:
- `Provider`: an organization or database whose data is used in general (a STAC provider,
  in the Items using it and in their Collection), e.g. GEM. Defined here if several datasets
  share it, else where it is used (e.g. a system operator).
- `Link`: the exact page a value of one Item comes from (a STAC link, in that Item only),
  e.g. a plant's page in GEM's wiki.
"""

from dataclasses import dataclass
from typing import Any

ROLES = {"licensor", "producer", "processor", "host"}  # as defined by STAC


@dataclass(frozen=True)
class Provider:
    """An organization or database whose data a dataset uses (becomes a STAC provider).

    Attributes:
        name (str): Its name.
        url (str): Its homepage.
        roles (tuple[str, ...]): Its STAC roles (s. ROLES). Defaults to ("producer",).
        use (str | None): What its data is used for, e.g. "Location". Defaults to None
            (e.g. for a system operator, the dataset's main provider).
        license (str | None): The license of its data, incl. link. Defaults to None (e.g.
            for a system operator, whose license is the Collection's).
    """

    name: str
    url: str
    roles: tuple[str, ...] = ("producer",)
    use: str | None = None
    license: str | None = None

    def __post_init__(self) -> None:
        """Raise on an unknown role: a typo fails on import, not on publishing.

        Raises:
            ValueError: If a role isn't in ROLES.
        """
        if unknown := set(self.roles) - ROLES:
            raise ValueError(f"'{self.name}' has roles STAC doesn't define: {unknown}")

    def to_stac(self) -> dict[str, Any]:
        """Write the provider as a STAC provider.

        Returns:
            dict[str, Any]: The STAC provider, its description giving use and license.
        """
        notes = [self.use, self.license and f"License: {self.license}"]
        description = "\n".join(note for note in notes if note)
        return {
            "name": self.name,
            "roles": list(self.roles),
            "url": self.url,
            **({"description": description} if description else {}),
        }


@dataclass(frozen=True)
class Link:
    """The exact page a value of an Item comes from (becomes a STAC link).

    Attributes:
        name (str): Who publishes the page, e.g. "Arauco".
        title (str): The page's title, or what it describes (e.g. a plant's name).
        url (str): The page's URL.
        viewed (str | None): The day it was last viewed (YYYY-MM-DD), as pages change.
            Defaults to None (e.g. for a match in a downloaded database).
    """

    name: str
    title: str
    url: str
    viewed: str | None = None

    def to_stac(self, use: str) -> dict[str, str]:
        """Write the link as a STAC link.

        Args:
            use (str): What the page is the source of, e.g. "Fuel type".

        Returns:
            dict[str, str]: The STAC link: "via" = to the non-STAC source of the Item.
        """
        viewed = f" (viewed {self.viewed})" if self.viewed else ""
        return {
            "rel": "via",
            "href": self.url,
            "title": f"{use}: {self.name} - {self.title}{viewed}",
        }


# ===========================================================================
# PROVIDERS
# ===========================================================================
ENERGYBENCH = Provider(
    name="EnergyBench Association",
    url="https://www.energybench.org",
    roles=("processor", "host"),
)

# ---------------------------------------------------------------------------
# Coordinate finding (s. docs/coordinate_finding.md)
# ---------------------------------------------------------------------------
GEM = Provider(
    name="Global Energy Monitor (GEM)",
    url="https://globalenergymonitor.org",
    use="Location",
    license="CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/)",
)
OSM = Provider(
    name="OpenStreetMap contributors",
    url="https://www.openstreetmap.org/copyright",
    use="Location",
    license="ODbL 1.0 (https://opendatacommons.org/licenses/odbl/1-0/)",
)
OSMPP = Provider(  # states no license for its data, which is OSM's
    name="osm-powerplants (Open Energy Transition)",
    url="https://github.com/open-energy-transition/osm-powerplants",
    use="Location",
    license="MIT for the code, the data is from OpenStreetMap (ODbL 1.0)",
)
PPM = Provider(
    name="powerplantmatching (PyPSA)",
    url="https://github.com/PyPSA/powerplantmatching",
    use="Location",
    license="CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/)",
)
NATURAL_EARTH = Provider(
    name="Natural Earth",
    url="https://www.naturalearthdata.com",
    use="Location",
    license="public domain (https://www.naturalearthdata.com/about/terms-of-use/)",
)
