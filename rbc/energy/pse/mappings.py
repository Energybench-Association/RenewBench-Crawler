"""PSE MAPPINGS."""

# ---------------------------------------------------------------------------
# Coordinate Finding Definitions (additions/overrides for OPERATOR_METADATA)
# ---------------------------------------------------------------------------
# ======= ENTITY NAMES =======
# Map: PSE-specific EGE terms → english translations
# Apply before fuzzy matching to properly resolve to the correct tokens, e.g. PSE's
# "EC Siekierki" & OSM's "Elektrociepłownia Siekierki".
EGE_NAME_BASE_TRANSLATIONS = {
    # from Operator (PSE)
    "EC": "combined heat and power plant",  # elektrociepłownia
    "JWCD": "unit",  # centrally dispatched generating unit (jednostka wytwórcza)
    # from Locators (GEM/OSMPP/OSM)
    "elektrociepłownia": "combined heat and power plant",
    "elektrownia": "power plant",
    "wodna": "hydro",
    "szczytowo-pompowa": "pumped storage",
}  # + no fuel mapping: PSE reports no fuels
EGE_NAME_TRANSLATIONS = EGE_NAME_BASE_TRANSLATIONS.copy()
for key, value in EGE_NAME_BASE_TRANSLATIONS.items():
    EGE_NAME_TRANSLATIONS[key.title()] = value


# ---------------------------------------------------------------------------
# Raw data definitions
# ---------------------------------------------------------------------------
# ======= OPERATING MODES =======
# Map: PSE's 'operating_mode' (gen-jw: 'Pobór', legacy report: 'Pompowanie') → mode
OPERATING_MODES = {
    "Generacja": "generation",
    "Pobór": "pumping",
    "Pompowanie": "pumping",
}


# ---------------------------------------------------------------------------
# STAC Definitions (the energy extension's vocabulary)
# ---------------------------------------------------------------------------
# ======= MEASUREMENT TYPES =======
# Map: PSE's raw data run (temporal resolution = report) → STAC measurement type
# (s. data_sources.md): PSE's daily reports give net values since 14 June 2024 (gen-jw).
MEASUREMENT_TYPES_TO_STAC = {
    "15min": "net_output",  # gen-jw, from 2024-06-14
    "1h": "gross_output",  # legacy report PL_GEN_MOC_JW_EPS, until 2024-06-13
}
