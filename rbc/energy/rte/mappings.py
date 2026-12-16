"""RTE MAPPINGS."""

from rbc.energy.entsoe.mappings import FRENCH_NAME_TRANSLATIONS
from rbc.energy.utils.stac.fuel import Fuel, RawFuel

# ---------------------------------------------------------------------------
# Coordinate Finding Definitions (additions/overrides for OPERATOR_METADATA)
# ---------------------------------------------------------------------------
# ======= FUEL TYPES =======
# Map: RTE's production type ('production_type') → fuel word coordinate finding compares
FUELTYPE_MAPPING = {
    "BIOMASS": "biomass",
    "FOSSIL_GAS": "gas",
    "FOSSIL_HARD_COAL": "coal",
    "FOSSIL_OIL": "oil",
    "HYDRO_PUMPED_STORAGE": "hydro",
    "HYDRO_RUN_OF_RIVER_AND_POUNDAGE": "hydro",
    "HYDRO_WATER_RESERVOIR": "hydro",
    "NUCLEAR": "nuclear",
    "SOLAR": "solar",
    "WASTE": "waste",
    "WIND_OFFSHORE": "wind",
    "WIND_ONSHORE": "wind",
    "ENERGY_STORAGE": "storage",  # batteries (not in RTE's user guide's list)
    "OTHER": "unknown",  # not in the user guide's list either
}

# ======= ENTITY NAMES =======
# RTE names its units as ENTSO-E does (e.g. 'BLAYAIS 1'), in French where they're words
EGE_NAME_TRANSLATIONS = FRENCH_NAME_TRANSLATIONS


# ---------------------------------------------------------------------------
# STAC Definitions (the energy extension's vocabulary)
# ---------------------------------------------------------------------------
# ======= FUEL TYPES =======
# Map: RTE's production type ('production_type', no subtype) → STAC fuel (s.
# FuelTypeDefiner). The types are ENTSO-E's production types (B01-B25), spelled out.
FUELS_TO_STAC: dict[RawFuel, Fuel] = {
    ("BIOMASS", None): Fuel("biomass"),
    ("FOSSIL_GAS", None): Fuel("gas"),
    ("FOSSIL_HARD_COAL", None): Fuel("coal"),  # hard coal: anthracite or bituminous
    ("FOSSIL_OIL", None): Fuel("oil"),  # oil products, not which one
    ("HYDRO_PUMPED_STORAGE", None): Fuel("storage"),  # pumped hydro (net: charging < 0)
    ("HYDRO_RUN_OF_RIVER_AND_POUNDAGE", None): Fuel("hydro", "run_of_river"),
    ("HYDRO_WATER_RESERVOIR", None): Fuel("hydro", "reservoir"),
    ("NUCLEAR", None): Fuel("nuclear"),
    ("SOLAR", None): Fuel("solar"),  # PV or CSP not stated
    ("WASTE", None): Fuel("waste"),
    ("WIND_OFFSHORE", None): Fuel("wind", "offshore"),
    ("WIND_ONSHORE", None): Fuel("wind", "onshore"),
    ("ENERGY_STORAGE", None): Fuel("storage"),  # batteries (net: charging < 0)
    # --- no type stated (from 2026-03 one unit, CERNAY: values -241 to 239 MW)
    ("OTHER", None): Fuel("unknown"),
}

# Set: RTE's production types the processor knows (an unknown one stops processing)
PRODUCTION_TYPES = frozenset(fuel for fuel, _ in FUELS_TO_STAC)
