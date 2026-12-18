"""WEATHER DATASETS.

What each regriddable source is and what its STAC Collections say about it: the model
and grid it comes from, its license, how to cite it, and what the regrid did to it
(s. `WeatherSource`, `WEATHER_SOURCES`).

Plain data, so that the STAC side can be tested without grid-doctor; which regridder
class serves a source is `rbc.weather.regridding.processor`'s.
"""

from dataclasses import dataclass, replace

from rbc.publish.stac import WeatherDatasetInfo

# Who processes the data, and so carries the lineage
_PROCESSOR = {
    "name": "EnergyBench Association",
    "roles": ["processor", "host"],
    "url": "https://www.energybench.org",
}


def _lineage(grid: str) -> str:
    """Write the lineage text of a source regridded from `grid`.

    Args:
        grid (str): The source's own grid, e.g. "regular lat/lon, 0.25 degrees".

    Returns:
        str: The processing extension's lineage, naming the resolution as
            `{Tres_verbose}` (s. `DatasetInfo.for_resolution`).
    """
    return (
        "Processing into Icechunk repositories:\n"
        f"- Grid: conservatively remapped with ESMF from the source's {grid} onto the "
        "HEALPix grid in nested cell ordering, one group per pyramid level. Each "
        "coarser level is the mean of every cell's four children, so a level holds the "
        "area average of the cells below it. Children that carry no value are left out "
        "of that mean, so a cell the source covers only in part holds the average of "
        "the part it covers.\n"
        "- Values: rounded onto the source's own precision step, so no mantissa bits "
        "are kept that the source never carried. Some variables stay packed as the "
        "source packed them, as integers with a scale factor.\n"
        "- Times: {Tres_verbose} steps on a regular UTC axis, each stamp the start of "
        "its step. Every level and variable of a repository shares that one axis.\n\n"
        "Processing into STAC metadata:\n"
        "- One Item per pyramid level, naming the group it is in and the cells it "
        "holds; a regional source's levels hold only the cells its domain touches."
    )


ERA5 = WeatherDatasetInfo(
    model="era5_global",
    model_long="ERA5 global reanalysis (ECMWF)",
    source_grid="regular lat/lon, 0.25 degrees",
    native_resolution="PT1H",
    title="ERA5 {tres_verbose} reanalysis on HEALPix",
    description=(
        "{Tres_verbose} ERA5 reanalysis fields, remapped onto a HEALPix pyramid. ERA5 "
        "is the fifth generation global reanalysis of the European Centre for "
        "Medium-Range Weather Forecasts (ECMWF), produced for the Copernicus Climate "
        "Change Service (C3S).\n\n"
        "Generated using Copernicus Climate Change Service information. Neither the "
        "European Commission nor ECMWF is responsible for any use of this data.\n\n"
    ),
    license="CC-BY-4.0",
    license_url="https://creativecommons.org/licenses/by/4.0/",
    # The Climate Data Store names the license of the single- and pressure-level
    # datasets as CC-BY. The terms it rests on are their own document, "Licence to
    # Use Copernicus Products", whose clause 5.1.1 asks for the attribution line the
    # description carries.
    license_notice_url="https://apps.ecmwf.int/datasets/licences/copernicus/",
    providers=[
        {
            "name": "European Centre for Medium-Range Weather Forecasts (ECMWF)",
            "roles": ["producer", "licensor"],
            "url": "https://www.ecmwf.int",
        },
        _PROCESSOR,
    ],
    citation=(
        "Hersbach, H. et al. (2020): The ERA5 global reanalysis. Quarterly Journal of "
        "the Royal Meteorological Society 146(730), 1999-2049, doi:10.1002/qj.3803. Data "
        "from the Copernicus Climate Change Service (C3S) Climate Data Store: single "
        "levels doi:10.24381/cds.adbb2d47, pressure levels doi:10.24381/cds.bd0915c6, "
        "model levels doi:10.24381/cds.143582cf. Remapped and published by the "
        "EnergyBench Association, https://www.energybench.org."
    ),
    lineage=_lineage("regular lat/lon grid of 0.25 degrees (about 31 km)"),
    values="{Tres_verbose} reanalysis fields",
    countries={},  # global
    continents=[],
    keywords=["ERA5", "ECMWF", "Copernicus", "reanalysis", "global"],
)

BARRA2_R2 = WeatherDatasetInfo(
    model="barra2_r2",
    model_long="BARRA2 regional reanalysis for Australia, 11 km (BARRA-R2)",
    source_grid="regular lat/lon, 0.11 degrees",
    native_resolution="PT1H",
    title="BARRA-R2 {tres_verbose} reanalysis on HEALPix",
    description=(
        "{Tres_verbose} BARRA-R2 reanalysis fields over Australia and the surrounding "
        "region, remapped onto a HEALPix pyramid. BARRA2 is the Australian Bureau of "
        "Meteorology's regional reanalysis, downscaling ERA5 to 11 km on the AUS-11 "
        "grid.\n\n"
        "A research product of the Bureau of Meteorology that has not been fully "
        "evaluated; s. the Bureau's documentation for its known issues.\n\n"
        "The production of BARRA2 was supported with funding from the Australian "
        "Climate Service.\n\n"
    ),
    license="CC-BY-4.0",
    license_url="https://creativecommons.org/licenses/by/4.0/",
    # What the raw files name in their own "license" attribute
    license_notice_url="https://doi.org/10.25914/1x6g-2v48",
    providers=[
        {
            "name": "Australian Bureau of Meteorology (BOM)",
            "roles": ["producer", "licensor"],
            "url": "https://www.bom.gov.au",
        },
        {
            "name": "National Computational Infrastructure (NCI) Australia",
            "roles": ["host"],
            "url": "https://nci.org.au",
        },
        _PROCESSOR,
    ],
    citation=(
        "Australian Bureau of Meteorology: BARRA2, atmospheric high-resolution "
        "regional reanalysis for Australia, version 2 (ob53), hosted by NCI "
        "Australia, doi:10.25914/1x6g-2v48. Remapped and published by the EnergyBench "
        "Association, https://www.energybench.org."
    ),
    lineage=_lineage("regular lat/lon grid of 0.11 degrees (about 11 km, AUS-11)"),
    values="{Tres_verbose} reanalysis fields",
    countries={"AU": "Australia"},
    continents=["Oceania"],
    keywords=["BARRA2", "BARRA-R2", "Australia", "reanalysis", "regional"],
)

BARRA2_C2 = WeatherDatasetInfo(
    model="barra2_c2",
    model_long="BARRA2 convection-permitting reanalysis for Australia, 4 km (BARRA-C2)",
    source_grid="regular lat/lon, 0.04 degrees",
    native_resolution="PT1H",
    title="BARRA-C2 {tres_verbose} reanalysis on HEALPix",
    description=(
        "{Tres_verbose} BARRA-C2 reanalysis fields over Australia, remapped onto a "
        "HEALPix pyramid. BARRA-C2 is the convection-permitting member of the "
        "Australian Bureau of Meteorology's regional reanalysis, at 4 km on the "
        "AUST-04 grid.\n\n"
        "A research product of the Bureau of Meteorology that has not been fully "
        "evaluated; s. the Bureau's documentation for its known issues.\n\n"
        "The production of BARRA2 was supported with funding from the Australian "
        "Climate Service.\n\n"
    ),
    license="CC-BY-4.0",
    license_url="https://creativecommons.org/licenses/by/4.0/",
    license_notice_url=BARRA2_R2.license_notice_url,
    providers=BARRA2_R2.providers,
    citation=BARRA2_R2.citation,
    lineage=_lineage("regular lat/lon grid of 0.04 degrees (about 4 km, AUST-04)"),
    values="{Tres_verbose} reanalysis fields",
    countries={"AU": "Australia"},
    continents=["Oceania"],
    keywords=["BARRA2", "BARRA-C2", "Australia", "reanalysis", "regional"],
)

ICON_DREAM_GLOBAL = WeatherDatasetInfo(
    model="icon_dream_global",
    model_long="ICON-DREAM global reanalysis (DWD)",
    source_grid="icosahedral ICON grid R03B07, about 13 km",
    native_resolution="PT1H",
    title="ICON-DREAM Global {tres_verbose} reanalysis on HEALPix",
    description=(
        "{Tres_verbose} ICON-DREAM fields, remapped onto a HEALPix pyramid. "
        "ICON-DREAM is Deutscher Wetterdienst's dual-resolution reanalysis for "
        "emulators, applications and monitoring, run on the global ICON grid at about "
        "13 km.\n\n"
        "Reuse is free with attribution: Deutscher Wetterdienst publishes its open "
        "data reanalysis products under Creative Commons Attribution 4.0.\n\n"
    ),
    license="CC-BY-4.0",
    license_url="https://creativecommons.org/licenses/by/4.0/",
    # What the DWD's own terms of use for the reanalysis products name
    license_notice_url=(
        "https://opendata.dwd.de/climate_environment/REA/Terms_of_use_REA.txt"
    ),
    providers=[
        {
            "name": "Deutscher Wetterdienst (DWD), Climate Data Center",
            "roles": ["producer", "licensor"],
            "url": "https://www.dwd.de",
        },
        _PROCESSOR,
    ],
    # As the DOI landing page asks for it, s. license_notice_url
    citation=(
        "Valmassoi, Arianna; Anlauf, Harald; Becker, Andreas; Keller, Jan D.; "
        "Krebber, Sibylle; Zängl, Günther; Potthast, Roland; Cress, Alexander; "
        "Fundel, Felix; Hanisch, Thomas; Lange, Martin; Steinert, Thorsten; "
        'Kaspar, Frank, "ICON-DREAM: ICON-Dual resolution Reanalysis for Emulators, '
        'Applications and Monitoring" The ICON-Dual resolution reanalysis version '
        "v1.0. Deutscher Wetterdienst, 2025, doi:10.5676/dwd/icon-dream_v1. "
        "Remapped and published by the EnergyBench Association, "
        "https://www.energybench.org."
    ),
    lineage=_lineage("icosahedral ICON grid R03B07 (about 13 km)"),
    values="{Tres_verbose} reanalysis fields",
    countries={},  # global
    continents=[],
    keywords=["ICON-DREAM", "ICON", "DWD", "reanalysis", "global"],
)

ICON_DREAM_EU = replace(
    ICON_DREAM_GLOBAL,
    model="icon_dream_eu",
    model_long="ICON-DREAM European reanalysis (DWD)",
    source_grid="icosahedral ICON grid R03B08, about 6.5 km",
    title="ICON-DREAM Europe {tres_verbose} reanalysis on HEALPix",
    description=(
        "{Tres_verbose} ICON-DREAM fields over Europe, remapped onto a HEALPix "
        "pyramid. ICON-DREAM is Deutscher Wetterdienst's dual-resolution reanalysis "
        "for emulators, applications and monitoring; its European nest runs at about "
        "6.5 km.\n\n"
        "Reuse is free with attribution: Deutscher Wetterdienst publishes its open "
        "data reanalysis products under Creative Commons Attribution 4.0.\n\n"
    ),
    lineage=_lineage("icosahedral ICON grid R03B08 (about 6.5 km)"),
    continents=["Europe"],
    keywords=["ICON-DREAM", "ICON", "DWD", "reanalysis", "Europe", "regional"],
)


@dataclass(frozen=True)
class WeatherSource:
    """One regriddable source: where its output goes and what it says about itself.

    Attributes:
        model_name (str): The model its repository is keyed by, e.g. "barra2_c2". Two
            sources share one where they are the same model at two resolutions.
        time_res (str): Its temporal resolution as the raw data names it, e.g. "20min"
            (s. `rbc.utils.temporal.get_resolution`).
        dataset (WeatherDatasetInfo): What its Collections say about it.
    """

    model_name: str
    time_res: str
    dataset: WeatherDatasetInfo


# Every source the regrid knows, keyed as the CLI and the raw directories name it.
# "barra2_c2" and "barra2_c2_20min" deliberately share one model_name: the same model
# and grid, sampled at two resolutions, so one repository each but one weight cache.
WEATHER_SOURCES: dict[str, WeatherSource] = {
    "era5_global": WeatherSource("era5_global", "1h", ERA5),
    "barra2_r2": WeatherSource("barra2_r2", "1h", BARRA2_R2),
    "barra2_c2": WeatherSource("barra2_c2", "1h", BARRA2_C2),
    "barra2_c2_20min": WeatherSource(
        "barra2_c2", "20min", replace(BARRA2_C2, native_resolution="PT20M")
    ),
    "icon_dream_global": WeatherSource("icon_dream_global", "1h", ICON_DREAM_GLOBAL),
    "icon_dream_eu": WeatherSource("icon_dream_eu", "1h", ICON_DREAM_EU),
}
