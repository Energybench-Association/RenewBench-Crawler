"""ONS DATASET.

What ONS's STAC Collections say about its data: source, license and our processing.
"""

from rbc.publish.providers import ENERGYBENCH, Provider
from rbc.publish.stac import DatasetInfo

SOURCE = "ons"

ONS_DATA_URL = "https://dados.ons.org.br/dataset/geracao-usina-2"
ONS_DATASET = DatasetInfo(
    sysop=SOURCE,
    sysop_long="Operador Nacional do Sistema Elétrico (ONS)",
    title="ONS (Brazil) {tres_verbose} generation per plant",
    description=(
        "{Tres_verbose} generation in MW (the hour's average, MWmed) of each power plant, "
        "plant group ('Conjunto de Usinas') and group of small plants ('Pequenas Usinas') of "
        "Brazil's National Interconnected System (SIN), as published by the Operador "
        "Nacional do Sistema Elétrico (ONS) on its open data portal. Tipo III plants and "
        "their groups hold ONS's generation forecasts, not measurements.\n\n"
        "Licensed under CC-BY (version not stated), crediting ONS as the source "
        f"({ONS_DATA_URL}). Not endorsed by ONS.\n\n"
    ),
    license="CC-BY",  # as ONS's notice names it: not an SPDX ID, which needs a version
    license_url="http://opendefinition.org/od/2.1/pt-br/",
    license_notice_url="https://dados.ons.org.br/dataset/geracao-usina-2#:~:text=Aviso,br",
    providers=[
        Provider(
            name="Operador Nacional do Sistema Elétrico (ONS)",
            url="https://www.ons.org.br",
            roles=("producer", "licensor"),
        ),
        ENERGYBENCH,
    ],
    citation=(
        "Operador Nacional do Sistema Elétrico (ONS), Brazil: generation per plant "
        f"(Geração por Usina em Base Horária), {ONS_DATA_URL}. Processed and published "
        "by the EnergyBench Association, https://www.energybench.org."
    ),
    lineage=(
        "Processing into Icechunk repositories:\n"
        "- Values: ONS's values ('val_geracao') are kept as reported, missing ones stay "
        "missing.\n"
        "- Times: converted from Brasília time (incl. DST until 2019) to UTC; the hour the "
        "clocks repeated, which ONS reports in one row for two hours, is left out.\n\n"
        "Processing into STAC metadata:\n"
        "- Mappings: plant and fuel types, operating modes and IDs are mapped to the STAC "
        "energy extension's fields.\n"
        "- Locations: found by matching plant names to open plant databases (GEM, "
        "osm-powerplants, OpenStreetMap)."
    ),
    values="{Tres_verbose} generation (MW)",
    countries={"BR": "Brazil"},
    continents=["South America"],
    keywords=["Brazil", "ONS"],
)
