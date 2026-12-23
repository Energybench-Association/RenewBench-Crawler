"""CEN DATASET.

What CEN's STAC Collections say about its data: source, license and our processing.
"""

from rbc.energy.cen.locator import LOCATION_PROVIDER
from rbc.publish.providers import ENERGYBENCH, Provider
from rbc.publish.stac import DatasetInfo

SOURCE = "cen"

CEN_DATASET = DatasetInfo(
    sysop=SOURCE,
    sysop_long="Coordinador Eléctrico Nacional (CEN)",
    title="CEN (Chile) {tres_verbose} generation per plant",
    description=(
        "{Tres_verbose} gross generation in MW of each power plant of Chile's National "
        "Electric System (SEN), as reported by the Coordinador Eléctrico Nacional "
        "(CEN) through its public information system (SIP) API.\n\nFor academic, "
        "non-commercial use only, citing the source, as CEN's terms of use allow "
        "(https://www.coordinador.cl/terminos-y-condiciones/). Not endorsed by CEN.\n\n"
    ),
    license="proprietary",
    license_url="https://www.coordinador.cl/terminos-y-condiciones/",
    providers=[
        Provider(
            name="Coordinador Eléctrico Nacional (CEN)",
            url="https://www.coordinador.cl",
            roles=("producer", "licensor"),
        ),
        ENERGYBENCH,
    ],
    citation=(
        "Coordinador Eléctrico Nacional (CEN), Chile: real generation per plant "
        "(Generación Real), Sistema de Información Pública, https://www.coordinador.cl. "
        "Processed and published by the EnergyBench Association, "
        "https://www.energybench.org."
    ),
    lineage=(
        "Processing into Icechunk repositories:\n"
        "- Values: a plant's operating configurations ('id_opreal') are summed per hour, "
        "a battery's charging counted as negative. Rows CEN's files repeat are dropped; "
        "where their values disagree, the plant's hour is left out.\n"
        "- Times: converted from Chile's local time (incl. DST) to UTC, CEN's placeholder "
        "rows for the hour the clocks skipped dropped.\n\n"
        "Processing into STAC metadata:\n"
        "- Mappings: technologies and IDs are mapped to the STAC energy extension's "
        "fields.\n"
        "- Locations: from CEN's plant information API endpoint "
        f"({LOCATION_PROVIDER.url}), "
        "else from matching plant names to open plant databases (GEM, osm-powerplants, "
        "OpenStreetMap)."
    ),
    values="{Tres_verbose} gross generation (MW)",
    countries={"CL": "Chile"},
    continents=["South America"],
    keywords=["Chile", "CEN"],
)
