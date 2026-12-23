"""AESO MAPPINGS."""

from rbc.energy.utils.mappings import OperatorInfo
from rbc.energy.utils.stac.fuel import CitedFuels, Fuel, Fuels, RawFuel
from rbc.publish.providers import GEM, Link

# ---------------------------------------------------------------------------
# Coordinate Finding Definitions
# ---------------------------------------------------------------------------
# ======= FUEL TYPES =======
# Map: AESO's 'Fuel Type' and 'Sub Fuel Type' → fuel words the locators use
FUELTYPE_MAPPING = {
    # main types
    "COAL": "coal",
    "DUAL FUEL": "coal, natural gas",  # coal units converted to co-fire gas (s. [1])
    "ENERGY STORAGE": "battery energy storage system",
    "GAS": "natural gas",  # has subtypes e.g. cogeneration (s. "subtypes for GAS")
    "HYDRO": "hydro",
    "SOLAR": "solar",
    "WIND": "wind",
    "OTHER": "thermal",  # has subtypes e.g. biomass, gas, oil (s. "subtypes for OTHER")
    # subtypes for GAS
    "COGENERATION": "natural gas cogeneration, combined heat and power, CHP",
    "COMBINED_CYCLE": "natural gas combined cycle",
    "SIMPLE_CYCLE": "natural gas simple cycle",
    "GAS_FIRED_STEAM": "natural gas steam",
    # subtypes for OTHER
    "Biomass": "biomass",
    "Wood/Refuse": "biomass wood",
    "Gas": "natural gas",
    "Gas cogen": "natural gas cogeneration, combined heat and power, CHP",
    "Oil/Gas": "oil, natural gas",
    # "Composite" names no fuel: left to the main type (Swan Hills: gas, geothermal)
}


# ---------------------------------------------------------------------------
# Operator Definition (OPERATOR_INFO, for coordinate finding & processing)
# ---------------------------------------------------------------------------
# AESO's raw data, as coordinate finding and the processor read it (s. OperatorInfo)
OPERATOR_INFO = OperatorInfo(
    name_matchable=True,
    country="Canada",
    region="Alberta",  # except for Fort Nelson (s. `AesoProcessor._get_own_coordinates`)
    name_col="Asset Name",  # e.g. 'AFG1 APF Athabasca' (= code + name)
    name_str_style="real",  # once code_col prefix is removed ('AFG1 ...')
    code_col="Asset Short Name",  # e.g. 'AFG1'
    fuel_col="Fuel Type",
    fuel_sub_col="Sub Fuel Type",
    fuel_mapping=FUELTYPE_MAPPING,
    time_col="Date (MST)",
    value_col="Volume",
    capacity_col="Maximum Capability",
)

# AESO's other raw columns (processing only)
MPT_COL = "Date (MPT)"  # Mountain Prevailing Time: the local clock, incl. DST


# ---------------------------------------------------------------------------
# STAC Definitions (the energy extension's vocabulary)
# ---------------------------------------------------------------------------
# ======= FUEL TYPES =======
# Map: AESO's ('Fuel Type', 'Sub Fuel Type') → STAC fuel(s), several = hybrid
FUELS_TO_STAC: dict[RawFuel, Fuels] = {
    ("COAL", "COAL"): Fuel("coal"),
    ("DUAL FUEL", "DUAL FUEL"): (Fuel("coal"), Fuel("gas")),  # gas-/coal-fired (s. [1])
    ("ENERGY STORAGE", "ENERGY STORAGE"): Fuel("storage"),
    ("GAS", "COGENERATION"): Fuel("gas"),
    ("GAS", "COMBINED_CYCLE"): Fuel("gas"),
    ("GAS", "SIMPLE_CYCLE"): Fuel("gas"),
    ("GAS", "GAS_FIRED_STEAM"): Fuel("gas"),  # former coal units, converted (s. [1])
    ("HYDRO", "HYDRO"): Fuel("hydro"),  # unknown if dam or river
    ("OTHER", "Biomass"): Fuel("biomass"),
    ("OTHER", "Wood/Refuse"): Fuel("biomass"),  # wood waste of pulp and saw mills
    ("OTHER", "Gas"): Fuel("gas"),
    ("OTHER", "Gas cogen"): Fuel("gas"),
    ("OTHER", "Oil/Gas"): (Fuel("oil"), Fuel("gas")),
    ("SOLAR", "SOLAR"): Fuel("solar"),
    ("WIND", "WIND"): Fuel("wind"),
}

# Manual map: AESO's combination w/o fuel → each EGE's own STAC fuel, by its global ID
FUELS_PER_EGE_TO_STAC: dict[RawFuel, dict[str, CitedFuels]] = {
    ("OTHER", "Composite"): {
        "aeso-srl1": CitedFuels(  # Swan Hills Geothermal: hybrid natural gas and geothermal
            fuels=(Fuel("geothermal"), Fuel("gas")),
            links=[
                Link(
                    name="Canada Energy Regulator (CER)",
                    title="Market Snapshot: Geothermal Power is stable and low carbon, but "
                    "what is its potential in Canada?",
                    url="https://neb-one.gc.ca/en/data-analysis/energy-markets/market-snapshots/2023/market-snapshot-geothermal-power-stable-low-carbon-what-is-potential-canada.html",
                    viewed="2026-12-23",
                ),
                Link(
                    name=GEM.name,
                    title="Swan Hills Co-Production geothermal power plant",
                    url="https://www.gem.wiki/Swan_Hills_Co-Production_geothermal_power_plant",
                    viewed="2026-12-23",
                ),
            ],
        ),
    },
}

# ===========================================================================
# SOURCES FOR DEFINITIONS
# ===========================================================================
# [1]: "DUAL FUEL" = "coal-fired [...] operate as either natural gas- or coal-fired, or both"
# Source: AESO's 2020 Annual Market Statistics report, p. 2, footnote 3
# https://www.aeso.ca/assets/Uploads/2020-Annual-Market-Stats-Final.pdf
