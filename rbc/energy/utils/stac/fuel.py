"""STAC FUEL FIELDS.

Operator-neutral rules for the STAC energy extension's fuel fields (energy:fuel_type,
energy:fuel_subtype, energy:hybrid_fuel_types), applied to an operator's EGEs before they
become STAC Items.
"""

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass

import pandas as pd

from rbc.energy.utils.stac.base import normalize_key, normalize_keys
from rbc.publish.providers import Link
from rbc.utils.errors import DataStructureError

# Map: energy:fuel_type values STAC Items may be defined as → their fuel_subtype(s)
FUELS: dict[str, set[str]] = {
    "biomass": {"chp"},
    "coal": {"anthracite", "bituminous", "lignite"},
    "gas": {"biogas", "cng", "lng", "lpg"},
    "geothermal": set(),
    "hydro": {"reservoir", "run_of_river"},
    "nuclear": set(),
    "oil": {"diesel", "fuel_oil", "petcoke"},
    "peat": set(),
    "solar": {"csp", "pv"},
    "storage": set(),
    "waste": {"industrial"},
    "wasteheat": {"chp"},
    "wind": {"offshore", "onshore"},
    "unknown": set(),  # e.g. a group of EGEs without clear member fueltypes
}


@dataclass(frozen=True)
class Fuel:
    """One fuel in STAC's vocabulary (s. FUELS), checked on creation."""

    type: str
    subtype: str | None = None

    def __post_init__(self) -> None:
        """Raise if the fuel isn't in FUELS: a typo fails on import, not on publishing.

        Raises:
            ValueError: If the type, or the subtype for this type, isn't in FUELS.
        """
        if self.type not in FUELS or (
            self.subtype is not None and self.subtype not in FUELS[self.type]
        ):
            raise ValueError(f"{self} isn't a fuel in FUELS.")


RawFuel = tuple[str, str | None]  # Sysops's original reported fuel (type, subtype)
Fuels = Fuel | tuple[Fuel, ...]  # one STAC fuel, or several for a hybrid


@dataclass(frozen=True)
class CitedFuels:
    """An EGE's manually defined STAC fuel(s), with the page(s) stating them.

    Attributes:
        fuels (Fuels): The STAC fuel(s), several = hybrid.
        links (list[Link]): The pages stating them, at least one.
    """

    fuels: Fuels
    links: list[Link]

    def __post_init__(self) -> None:
        """Raise if there is no link: it fails on import, not on publishing.

        Raises:
            ValueError: If there is no link.
        """
        if not self.links:
            raise ValueError(f"{self.fuels} needs a link to a page stating it.")


class FuelTypeDefiner:
    """Define an operator's EGEs' STAC fuel fields from their reported fuels (s. FUELS).

    Unlike a `FieldDefiner` subclass, this reads two sysop columns (fuel and subfuel) and all
    of an EGE's rows, and returns several fields. Same as `FieldDefiner`, the values (fuels)
    are checked on creation (s. `Fuel`). All values are normalized (no case, accents or
    punctuation) before being compared, as operators may spell the same fuel in several ways.

    Attributes:
        fuels (dict[Hashable, Fuels]): Map of normalized reported fuels (type, subtype) →
            its STAC fuel (or several if it's a hybrid).
        fuels_per_ege (dict[Hashable, Mapping[str, CitedFuels]]): Map of normalized reported
            non-classifiable fuels (type, subtype) → each EGE's cited STAC fuel(s) by its ID.
    """

    def __init__(
        self,
        fuels: Mapping[RawFuel, Fuels],
        fuels_per_ege: Mapping[RawFuel, Mapping[str, CitedFuels]] | None = None,
    ) -> None:
        """Initialize the definer with the operator's fuels.

        Args:
            fuels (Mapping[RawFuel, Fuels]): Map of reported, classifiable fuels (type,
                subtype) → their STAC equivalents. If several are provided, it's a hybrid
                (e.g. AESO's "Oil/Gas": (Fuel("oil"), Fuel("gas"))).
            fuels_per_ege (Mapping[RawFuel, Mapping[str, CitedFuels]] | None, optional):
                Nested map of reported non-classifiable fuels (type, subtype) → the EGE's
                global IDs and their specific STAC fuel(s), several = hybrid, with the
                pages stating them. This is for fuels that aren't proper types in
                themselves (e.g. cogeneration) and EGEs that report them. Defaults to None.
        """
        self.fuels = normalize_keys(fuels)
        self.fuels_per_ege = normalize_keys(fuels_per_ege or {})

    def map(self, df: pd.DataFrame, by: tuple[str, ...] = ("id",)) -> pd.DataFrame:
        """Get each EGE's STAC fuel fields from its reported fuels.

        Each EGE has at least one fuel type (with a fuel subtype if it reports one). If it
        has multiple fuel types (e.g. an EGE with a diesel and a gas configuration), it's
        defined as a hybrid.

        Args:
            df (pd.DataFrame): The EGE rows with the `by` columns, "fuel_type" and
                "fuel_subtype", as the operator reports them (several rows per EGE).
            by (tuple[str, ...], optional): The columns to define the fields per, "id"
                first, e.g. ("id", "since") for each variant of an EGE. Defaults to ("id",).

        Returns:
            pd.DataFrame: The dataframe indexed by the `by` columns with STAC values in
                columns "fuel_type", "fuel_subtype" (=list) and "hybrid_fuel_types" (=list;
                only for hybrids), plus "fuel_links" (=list; only for fuels defined per
                EGE).

        Raises:
            DataStructureError: If a reported fuel has no mapping (or an EGE none of its own),
                listing all of them.
        """
        rows: list[tuple] = []
        links: dict[tuple, list[Link]] = defaultdict(list)
        unknown: set[tuple] = set()
        cols = [*by, "fuel_type", "fuel_subtype"]
        for *keys, main, sub in df[cols].drop_duplicates().itertuples(index=False):
            raw = (
                main if isinstance(main, str) else None,
                sub if isinstance(sub, str) else None,
            )
            key = normalize_key(raw)
            fuel: Fuels | None

            if key in self.fuels_per_ege:
                cited = self.fuels_per_ege[key].get(keys[0])  # by the EGE's ID
                if cited is None:
                    unknown.add((*raw, keys[0]))  # as the operator spells it
                    continue
                fuel = cited.fuels
                links[tuple(keys)] += cited.links

            elif key in self.fuels:
                fuel = self.fuels[key]

            else:
                unknown.add(raw)
                continue

            for f in fuel if isinstance(fuel, tuple) else (fuel,):
                rows.append((*keys, f.type, f.subtype))

        if unknown:
            listed = sorted(unknown, key=str)
            raise DataStructureError(f"Fuels without a STAC energy:fuel_type: {listed}")

        df_fuels = self._combine(pd.DataFrame(rows, columns=cols), by=by)
        df_fuels["fuel_links"] = [
            links.get(keys if isinstance(keys, tuple) else (keys,))
            for keys in df_fuels.index
        ]
        return df_fuels

    # ------------------------------------------------------------------
    # HELPERS
    # ------------------------------------------------------------------
    @staticmethod
    def _combine(fuels: pd.DataFrame, by: tuple[str, ...] = ("id",)) -> pd.DataFrame:
        """Combine each EGE's STAC fuels into its fuel fields.

        Args:
            fuels (pd.DataFrame): One row per EGE and STAC fuel, with the `by` columns,
                "fuel_type" and "fuel_subtype".
            by (tuple[str, ...], optional): The columns to combine per (s. `map`).
                Defaults to ("id",).

        Returns:
            pd.DataFrame: The dataframe indexed by the `by` columns with "fuel_type",
                "fuel_subtype" (all its fuels' subtypes, also a hybrid's) and
                "hybrid_fuel_types" (s. `map`).
        """
        rows: list[tuple] = []
        for keys, group in fuels.groupby(list(by)):
            types = sorted(set(group["fuel_type"]))
            subtypes = sorted(set(group["fuel_subtype"].dropna())) or None
            if len(types) == 1:
                rows.append((*keys, types[0], subtypes, None))
            else:
                rows.append((*keys, "hybrid", subtypes, types))

        columns = [*by, "fuel_type", "fuel_subtype", "hybrid_fuel_types"]
        return pd.DataFrame(rows, columns=columns).set_index(list(by))
