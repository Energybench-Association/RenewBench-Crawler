"""Mappings used by the coordinate locator orchestrator.

This module collects the operators' metadata (each defined in its own
`rbc/energy/<sysop>/mappings.py`) for running the pipelines, and holds other global
parameters for coordinate finding. They are mainly used by the pipeline modules and
utility helpers.
"""

from rbc.energy.adme.mappings import OPERATOR_INFO as ADME_INFO
from rbc.energy.aemo.mappings import OPERATOR_INFO as AEMO_INFO
from rbc.energy.aeso.mappings import OPERATOR_INFO as AESO_INFO
from rbc.energy.cen.mappings import OPERATOR_INFO as CEN_INFO
from rbc.energy.eat.mappings import OPERATOR_INFO as EAT_INFO
from rbc.energy.eia.mappings import OPERATOR_INFO as EIA_INFO
from rbc.energy.entsoe.mappings import OPERATOR_INFO as ENTSOE_INFO
from rbc.energy.epias.mappings import OPERATOR_INFO as EPIAS_INFO
from rbc.energy.ieso.mappings import OPERATOR_INFO as IESO_INFO
from rbc.energy.ons.mappings import OPERATOR_INFO as ONS_INFO
from rbc.energy.rei.mappings import OPERATOR_INFO as REI_INFO
from rbc.energy.taipower.mappings import OPERATOR_INFO as TAIPOWER_INFO
from rbc.energy.utils.mappings import OperatorInfo

# ---------------------------------------------------------------------------
# Systems Operator Definitions (energy sources)
# ---------------------------------------------------------------------------
# Definitions of column names only
SYSOP_NAME_COL = "sysop.name"
SYSOP_CODE_COL = "sysop.code"
SYSOP_FUEL_COL = "sysop.fueltype"
SYSOP_FUEL_SUB_COL = "sysop.subfueltype"
SYSOP_REGION_COL = "sysop.region"

# Locator prefix of the coordinates an operator supplies itself (e.g. CEN's registry). A
# caller adds them before matching as "official.lat", "official.lon", "official.match_method"
OFFICIAL_LOCATOR = "official"

# Map: OperatorInfo attribute → header the data will be published under in output df
OPERATOR_COLUMNS: dict[str, str] = {
    "name_col": SYSOP_NAME_COL,
    "code_col": SYSOP_CODE_COL,
    "fuel_col": SYSOP_FUEL_COL,
    "fuel_sub_col": SYSOP_FUEL_SUB_COL,
    "region_col": SYSOP_REGION_COL,
}

# Map: Sysop name → its metadata (defining details) for location finding (e.g. column names)
OPERATOR_METADATA: dict[str, OperatorInfo] = {
    "adme": ADME_INFO,
    "aemo": AEMO_INFO,
    "aeso": AESO_INFO,
    "cen": CEN_INFO,
    "eat": EAT_INFO,
    "eia": EIA_INFO,
    "entsoe": ENTSOE_INFO,
    "epias": EPIAS_INFO,
    "ieso": IESO_INFO,
    "ons": ONS_INFO,
    "rei": REI_INFO,
    "taipower": TAIPOWER_INFO,
}

# ---------------------------------------------------------------------------
# Country Definitions
# ---------------------------------------------------------------------------
# Map: Country codes (ISO3166-1:alpha-2) → OSM relation IDs (from update_osm_relation_ids.py)
COUNTRY_OSM_RELATION_ID_MAP: dict[str, int] = {
    "AL": 53292,
    "AT": 16239,
    "AU": 80500,
    "BA": 2528142,
    "BE": 52411,
    "BG": 186382,
    "BR": 59470,
    "CA": 1428125,
    "CH": 51701,
    "CL": 167454,
    "CZ": 51684,
    "DE": 51477,
    "DK": 50046,
    "EE": 79510,
    "ES": 1311341,
    "FI": 54224,
    "FR": 2202162,
    "GB": 62149,
    "GE": 28699,
    "GR": 192307,
    "HU": 21335,
    "IE": 62273,
    "IT": 365331,
    "JP": 382313,
    "LT": 72596,
    "LV": 72594,
    "MD": 58974,
    "ME": 53296,
    "MK": 53293,
    "NL": 2323309,
    "NO": 2978650,
    "NZ": 556706,
    "PL": 49715,
    "PT": 295480,
    "RO": 90689,
    "RS": 1741311,
    "SE": 52822,
    "SI": 218657,
    "SK": 14296,
    "TR": 174737,
    "TW": 449220,
    "US": 148838,
    "UY": 287072,
    "XK": 2088990,
}

# ---------------------------------------------------------------------------
# Matching Definitions (name, fueltype)
# ---------------------------------------------------------------------------
# Set: Tokens that indicate a generic EGE-related term to be removed in name matching. Uses:
# - remove unhelpful content from "normal" names (e.g. 'Sloe unit 20' → ['Sloe']).
# - safely remove from "glued" names (e.g. 'ENGURIUNIT_5' → ['enguri', '5'])
GENERIC_UNIT_TOKENS: frozenset[str] = frozenset(
    {
        "complex",
        "complexo",
        "unit",
        "units",
        "block",
        "bloco",
        "blok",
        "conj.",
        "conjunto",
        "group",
        "groep",
        "generator",
        "gen",
        "g",
    }
)

# Set: Tokens that indicate a generic energy-related term instead of a matchable name. Uses:
# - reduce weight of generic terms (e.g. 'Sloe station' → {'sloe': 1.0, 'station': 0.x}).
GENERIC_ENERGY_TOKENS: frozenset[str] = frozenset(
    {
        "power",
        "plant",
        "park",
        "station",
        "farm",
        "project",
        "energy",
        "electric",
        "house",
        # fueltypes
        "wind",
        "solar",
        "nuclear",
        "hydro",
        "hydroelectric",
        "biomass",
        "thermal",
        "coal",
        "oil",
        "gas",
        "waste",
    }
)
