"""SMARD MAPPINGS."""

import re

from rbc.energy.utils.stac.fuel import Fuel, RawFuel

# ---------------------------------------------------------------------------
# STAC Definitions (the energy extension's vocabulary)
# ---------------------------------------------------------------------------
# ======= FUEL TYPES =======
# Map: SMARD's energy carrier ('Energieträger', German) → STAC fuel (s. FuelTypeDefiner)
FUELS_TO_STAC: dict[RawFuel, Fuel] = {
    ("Braunkohle", None): Fuel("coal", "lignite"),
    ("Steinkohle", None): Fuel("coal"),  # hard coal: anthracite or bituminous
    ("Erdgas", None): Fuel("gas"),
    ("Mineralölprodukte", None): Fuel("oil"),  # oil products, not which one
    ("Pumpspeicher", None): Fuel("storage"),  # pumped hydro (its generation only)
    ("Biomasse", None): Fuel("biomass"),
    ("Abfall", None): Fuel("waste"),
    # --- other non-renewable fuels (e.g. steel works' gases), not which one
    ("Sonstige Energieträger (nicht erneuerbar)", None): Fuel("unknown"),
}
# Manual map: SMARD's carrier w/o fuel → each EGE's own STAC fuel, by its global ID
FUELS_PER_EGE_TO_STAC: dict[RawFuel, dict[str, Fuel]] = {
    # heat: steam turbines (DT) driven by another unit's exhaust heat
    ("Wärme", None): {
        "smard-6147": Fuel("gas"),  # Heizkraftwerk Köln-Niehl DT 2 (CCGT Niehl 2)
        "smard-6160": Fuel("gas"),  # Kraftwerk Lichterfelde (CCGT: one series, DT + GT)
        "smard-5586": Fuel("gas"),  # GuD Ludwigshafen Mitte DT10 (GuD = CCGT)
        "smard-5751": Fuel("gas"),  # GuD Ludwigshafen Süd DT (GuD = CCGT)
    },
}

# ======= STATUSES =======
# Map: pattern of SMARD's status ('Status', German) → STAC status, None if it depends on
# whether the EGE generated recently (s. `SmardProcessor._get_statuses`). The first
# pattern that matches a (lowercase) status wins.
STATUS_PATTERNS_TO_STAC: list[tuple[re.Pattern, str | None]] = [
    (re.compile(r"^in betrieb"), "active"),  # in operation
    (re.compile(r"^endgültig stillgelegt"), "decommissioned"),  # permanently closed
    # grid reserve (§ 13b EnWG, KVBG), capacity reserve (§ 13e EnWG): off the market,
    # running only on the TSOs' request
    (re.compile(r"^netzreserve|^kapazitätsreserve"), None),
    (re.compile(r"^vorläufig stillgelegt"), None),  # temporarily closed
]
