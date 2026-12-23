"""CEN MAPPINGS."""

from rbc.energy.utils.mappings import OperatorInfo
from rbc.energy.utils.stac.fuel import CitedFuels, Fuel, RawFuel
from rbc.publish.providers import GEM, OSM, Link

# ---------------------------------------------------------------------------
# Coordinate Finding Definitions
# ---------------------------------------------------------------------------
# ======= FUEL TYPES =======
FUELTYPE_BASE_MAPPING = {
    # main types
    "Térmica": "thermal",
    "Nuclear": "nuclear",
    "Hidráulica": "hydro",
    "Geotérmica": "geothermal",
    "Eólica": "wind",
    "Solar": "solar",
    "BESS": "battery energy storage system",
    # subtypes for Térmica (thermal)
    "Diésel": "diesel oil",
    "Fuel Oil": "fuel oil",
    "Carbón": "coal",
    "Gas Natural": "natural gas",
    "BioGas": "biogas gas",
    "Biomasa": "biomass",
    "Cogeneración": "cogeneration, combined heat and power, CHP (gas, oil, diesel, biogas, biomass)",
    "Termosolar": "concentrated solar power, CSP",
    "PetCoke": "petroleum coke, petcoke",
    "GLP": "liquefied petroleum gas, LPG",
    # subtypes for Hidráulica (hydro)
    "Embalse": "hydro dam reservoir",
    "Pasada": "hydro river",
    # subtypes for BESS (battery storage)
    "Inyección": "battery storage discharge injection",
    "Retiro": "battery storage charge withdrawal",
}
FUELTYPE_MAPPING = FUELTYPE_BASE_MAPPING.copy()
for key, value in FUELTYPE_BASE_MAPPING.items():
    key = key.title()
    if key.endswith("a"):
        FUELTYPE_MAPPING[key[:-1] + "o"] = value
        FUELTYPE_MAPPING[key + "s"] = value


# ======= ENTITY NAMES =======
# Map: CEN-specific EGE terms → english translations
# Apply before fuzzy matching to properly resolve to the correct tokens.
EGE_NAME_BASE_TRANSLATIONS = {
    # from Operator (CEN)
    "los": "",
    "las": "",
    "del": "",  # article, like "los"/"las"
    "parque": "park",
    "TER": "thermal",  # térmica
    "GEO": "geothermal",  # geotérmica
    "HE": "hydro",  # hidroeléctrica
    "HP": "hydro river",  # hidroeléctrica de pasada
    "MCH": "mini hydro",  # mini central hidroeléctrica
    "PE": "wind farm",  # parque eólico
    "CSP": "concentrated solar power",  # concentración solar de potencia
    "PFV": "photovoltaic solar park",  # parque fotovoltaico
    "PVF": "photovoltaic solar park",  # typo for PFV (1 EGE)
    "PSF": "photovoltaic solar park",  # parque solar fotovoltaico
    "PVP": "photovoltaic solar park",
    "PMG": "small generator",  # pequeño medio de generación
    "PMGD": "small distributed generator",  # pequeño medio de generación distribuido
    "SAE": "storage",  # sistema de almacenamiento de energía
    # from Locators (GEM/OSMPP/OSM)
    "central": "power plant",
    "planta": "plant",
    "fotovoltaico": "photovoltaic solar",
    "fotovoltaica": "photovoltaic solar",
    "hidroelectrica": "hydro",
    "termoelectrica": "thermal",
}  # + FUELTYPE_BASE_MAPPING --> added together in coordinate finding (BasePipeline.__init__)
EGE_NAME_TRANSLATIONS = EGE_NAME_BASE_TRANSLATIONS.copy()
for key, value in EGE_NAME_BASE_TRANSLATIONS.items():
    key = key.title()
    if len(key) > 3:
        if key.endswith("a") or key.endswith("e"):
            EGE_NAME_TRANSLATIONS[key + "s"] = value
        elif key.endswith("r"):
            EGE_NAME_TRANSLATIONS[key + "es"] = value
        elif key.endswith("al"):
            EGE_NAME_TRANSLATIONS[key.removesuffix("l") + "es"] = value
        elif key.endswith("el"):
            EGE_NAME_TRANSLATIONS[key.removesuffix("l") + "is"] = value


# ---------------------------------------------------------------------------
# Operator Definition (OPERATOR_INFO, for coordinate finding & processing)
# ---------------------------------------------------------------------------
# CEN's raw data, as coordinate finding and the processor read it (s. OperatorInfo)
OPERATOR_INFO = OperatorInfo(
    name_matchable=True,
    country="Chile",
    name_col="central",
    name_str_style="real",
    name_mapping=EGE_NAME_TRANSLATIONS,
    fuel_col="tipo_tecnologia",
    fuel_sub_col="subtipo_tecnologia",
    fuel_mapping=FUELTYPE_MAPPING,
    code_col="id_central",
    time_col="fecha_hora",
    value_col="gen_real_mw",
    capacity_col="potencia_maxima",
    operator_col="propietario",
)

# CEN's other raw columns (processing only)
CONFIG_COL = "id_opreal"  # a CEN EGE's ('central') operating configuration
HOUR_COL = (
    "hora"  # the local clock's hour (1-24, 25 after DST ends; s. `_hours_to_utc`)
)


# ---------------------------------------------------------------------------
# STAC Definitions (the energy extension's vocabulary)
# ---------------------------------------------------------------------------
# ======= FUEL TYPES =======
# Map: CEN's (tipo_tecnologia, subtipo_tecnologia) → STAC fuel (s. FuelTypeDefiner)
FUELS_TO_STAC: dict[RawFuel, Fuel] = {
    ("Solar", None): Fuel("solar", "pv"),  # = PV; Termosolar (s. below) = CSP
    ("Eólica", None): Fuel("wind"),  # unknown if on- or offshore
    ("Geotérmica", None): Fuel("geothermal"),
    ("Hidráulica", "Embalse"): Fuel("hydro", "reservoir"),
    ("Hidráulica", "Pasada"): Fuel("hydro", "run_of_river"),
    ("BESS", "Inyección"): Fuel("storage"),  # discharging
    ("BESS", "Retiro"): Fuel("storage"),  # charging
    ("Térmica", "Carbón"): Fuel("coal"),
    ("Térmica", "Gas Natural"): Fuel("gas"),
    ("Térmica", "GLP"): Fuel("gas", "lpg"),
    ("Térmica", "BioGas"): Fuel("gas", "biogas"),
    ("Térmica", "Diésel"): Fuel("oil", "diesel"),
    ("Térmica", "Fuel Oil"): Fuel("oil", "fuel_oil"),
    ("Térmica", "PetCoke"): Fuel("oil", "petcoke"),  # petroleum coke
    ("Térmica", "Biomasa"): Fuel("biomass"),
    ("Térmica", "Termosolar"): Fuel("solar", "csp"),
}

# Manual map: CEN's combination w/o fuel → each EGE's own STAC fuel, by its global ID
FUELS_PER_EGE_TO_STAC: dict[RawFuel, dict[str, CitedFuels]] = {
    ("Térmica", "Cogeneración"): {  # combined heat and power = "chp"
        # PLANTA DE ACIDO SULFURICO MEJILLONES: steam from the acid process' heat
        # Inspection report DFZ-2024-80-II-RCA, 2024-06, p. 2 (PDF p. 3), section 1:
        # "vapor producido al recuperar el calor de los procesos propios de la planta"
        "cen-397": CitedFuels(
            fuels=Fuel("wasteheat", "chp"),
            links=[
                Link(
                    name="Superintendencia del Medio Ambiente (SMA)",
                    title="Planta Ácido Sulfúrico Mejillones, inspection report "
                    "DFZ-2024-80-II-RCA",
                    url="https://snifa.sma.gob.cl/General/Descargar/1104370862",
                    viewed="2026-12-23",
                )
            ],
        ),
        # ARAUCO MAPA: "bioenergy: wood & other biomass (solids)" (GEM)
        "cen-1844": CitedFuels(
            fuels=Fuel("biomass", "chp"),
            links=[
                Link(
                    name=GEM.name,
                    title="Arauco power station",
                    url="https://www.gem.wiki/Arauco_power_station",
                    viewed="2026-12-23",
                ),
                Link(
                    name="Arauco",
                    title="ARAUCO approves the construction of MAPA, the largest "
                    "investment in the company's history",
                    url="https://arauco.com/mo/?p=5824",
                    viewed="2026-12-23",
                ),
            ],
        ),
        # NUEVA ALDEA: plant:source=biomass, operator=Arauco Bioenergía (OSM)
        "cen-1907": CitedFuels(
            fuels=Fuel("biomass", "chp"),
            links=[
                Link(
                    name=OSM.name,
                    title="Central Termoeléctrica Nueva Aldea",
                    url="https://www.openstreetmap.org/way/1203909128",
                    viewed="2026-12-23",
                )
            ],
        ),
    },
}
