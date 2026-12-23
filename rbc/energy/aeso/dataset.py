"""AESO DATASET.

What AESO's STAC Collections say about its data: source, license and our processing.
"""

from rbc.energy.aeso.locator import LOCATION_PROVIDER
from rbc.publish.providers import ENERGYBENCH, Provider
from rbc.publish.stac import DatasetInfo

SOURCE = "aeso"

AESO_DATA_URL = "https://www.aeso.ca/market/market-and-system-reporting/data-requests/historical-generation-data/"
AESO_DATASET = DatasetInfo(
    sysop=SOURCE,
    sysop_long="Alberta Electric System Operator (AESO)",
    title="AESO (Canada, Alberta) {tres_verbose} generation per asset",
    description=(
        "{Tres_verbose} generation in MW (the interval's average) of each generating "
        "asset of the Alberta Interconnected Electric System (AIES), as published by the "
        "Alberta Electric System Operator (AESO) in its historical Current Supply and "
        "Demand (CSD) data. It is what was generated at the unit, not the settlement "
        "meter data, i.e. not necessarily what was delivered to the grid.\n\n"
        "Copyright © Alberta Electric System Operator. All rights reserved. "
        "Officially for non-commercial, personal or educational use only "
        "(https://www.aeso.ca/legal/). Express written permission for reuse in EnergyBench "
        "obtained on 2026-11-30. Not endorsed by AESO.\n\n"
    ),
    license="proprietary",
    license_url="https://www.aeso.ca/legal/",
    providers=[
        Provider(
            name="Alberta Electric System Operator (AESO)",
            url="https://www.aeso.ca",
            roles=("producer", "licensor"),
        ),
        ENERGYBENCH,
    ],
    citation=(
        "Alberta Electric System Operator (AESO), Canada: historical generation data "
        f"(CSD), {AESO_DATA_URL}. Processed and published by the EnergyBench "
        "Association, https://www.energybench.org."
    ),
    lineage=(
        "Processing into Icechunk repositories:\n"
        "- Values: AESO's values ('Volume', the interval's average in MW) are kept as "
        "reported, a storage asset's charging as negative.\n"
        "- Times: converted from Mountain Standard Time ('Date (MST)', UTC-7 all year) "
        "to UTC.\n\n"
        "Processing into STAC metadata:\n"
        "- Mappings: fuel types and IDs are mapped to the STAC energy extension's "
        "fields, the operator is the asset's pool participant.\n"
        "- Locations: from AESO's map of existing generation units "
        f"({LOCATION_PROVIDER.url}), "
        "else from matching asset names to open plant databases (GEM, osm-powerplants, "
        "OpenStreetMap)."
    ),
    values="{Tres_verbose} generation (MW)",
    countries={"CA": "Canada"},
    continents=["North America"],
    keywords=["Canada", "Alberta", "AESO"],
)
