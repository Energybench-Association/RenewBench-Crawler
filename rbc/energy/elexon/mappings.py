"""ELEXON MAPPINGS."""

from rbc.energy.utils.stac.fuel import Fuel, RawFuel

# ---------------------------------------------------------------------------
# Coordinate Finding Definitions (additions/overrides for OPERATOR_METADATA)
# ---------------------------------------------------------------------------
# ======= FUEL TYPES =======
# Map: Elexon's BM unit fuel types (reference data's 'fuelType') → English fuel words
FUELTYPE_MAPPING = {
    "WIND": "wind",
    "CCGT": "gas",
    "OCGT": "gas",
    "NPSHYD": "hydro",  # non-pumped-storage hydro
    "PS": "hydro",  # pumped storage
    "BIOMASS": "biomass",
    "NUCLEAR": "nuclear",
    "COAL": "coal",
}


# ---------------------------------------------------------------------------
# STAC Definitions (the energy extension's vocabulary)
# ---------------------------------------------------------------------------
# ======= FUEL TYPES =======
# Map: Elexon's (fuelType, None) → STAC fuel (s. FuelTypeDefiner). Elexon gives only one
# fuel column, and only for the BM units in its current reference list.
FUELS_TO_STAC: dict[RawFuel, Fuel] = {
    ("WIND", None): Fuel("wind"),  # unknown if on- or offshore
    ("CCGT", None): Fuel("gas"),
    ("OCGT", None): Fuel("gas"),
    ("NPSHYD", None): Fuel("hydro"),  # non-pumped-storage: unknown if dam or river
    ("PS", None): Fuel("storage"),  # pumped storage
    ("BIOMASS", None): Fuel("biomass"),
    ("NUCLEAR", None): Fuel("nuclear"),
    ("COAL", None): Fuel("coal"),
    ("OTHER", None): Fuel("unknown"),
    # --- interconnectors (e.g. INTFR, INTNEM): electricity from abroad, not a fuel
    ("INTELEC", None): Fuel("unknown"),
    ("INTEW", None): Fuel("unknown"),
    ("INTFR", None): Fuel("unknown"),
    ("INTGRNL", None): Fuel("unknown"),
    ("INTIFA2", None): Fuel("unknown"),
    ("INTIRL", None): Fuel("unknown"),
    ("INTNED", None): Fuel("unknown"),
    ("INTNEM", None): Fuel("unknown"),
    ("INTNSL", None): Fuel("unknown"),
    ("INTVKL", None): Fuel("unknown"),
    # --- no fuel type given (most BM units, incl. all not in the current reference list):
    # a missing value normalizes to "" (s. FuelTypeDefiner)
    ("", None): Fuel("unknown"),
}

# ======= ENTITY TYPES =======
# Map: Elexon's 'bmUnitType' → STAC entity type
ENTITY_TYPES_TO_STAC = {
    "T": "unit",  # directly connected to the transmission system
    "E": "unit",  # embedded in a distribution network
    "G": "portfolio",  # supplier's additional BM unit: many sites in one GSP group
    "S": "portfolio",  # supplier's base BM unit: all its other sites in one GSP group
    "V": "portfolio",  # virtual lead party's secondary BM unit: aggregated assets
    "I": "unknown",  # interconnector user's BM unit: flows across a link, not a site
}

# ======= MEASUREMENT TYPES =======
# Map: Elexon's 'bmUnitType' → STAC measurement type (s. data_sources.md)
MEASUREMENT_TYPES_TO_STAC = {
    # metered volume at the unit's boundary point: export minus import
    "T": "net_output",
    "E": "net_output",
    # sums of many sites' meters (mostly consumption) or interconnector volumes
    "G": "unknown",
    "S": "unknown",
    "V": "unknown",
    "I": "unknown",
}
