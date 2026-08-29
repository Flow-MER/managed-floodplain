from dataclasses import dataclass
from pathlib import Path


@dataclass
class Config:
    """Configuration for FlowMER ecosystem analysis."""

    water_year: str = "2425"

    root_workspace: Path = Path(r"g:\FlowMER")

    inundation_gdb: Path = Path(r"G:\FlowMER\Cew_Inundation_2014-2025.gdb")

    annual_cew_raster: Path = Path(rf"G:\FlowMER\AnnualInundationTIFs\inundation{water_year}.tif")
    flowmer_anae_rivers_path: Path = (
        root_workspace
        / r"ANAEv3_Rivers_CEWfrequency_added\Waterways_ANAE_Geofabric3\Waterways_ANAE_Geofabric3.shp"
    )
    # Managed Floodplain paths
    valleys_path: Path = Path(r"G:\FlowMER\CEWO_MDB_Valleys_FM2.gpkg")
    managed_fp_base: Path = Path(r"G:\FlowMER\Managed_Floodplain_FlowMER_2026.shp")

    output_crs: str = "EPSG:3577"  # GDA_1994_Australia_Albers
    log_dir: Path = Path("log")

    def __post_init__(self):
        self.root_workspace.mkdir(parents=True, exist_ok=True)
        self.output_folder = self.root_workspace / f"year_{self.water_year}"
        self.output_folder.mkdir(parents=True, exist_ok=True)


# Instantiate config
config = Config()
