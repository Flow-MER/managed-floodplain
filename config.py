from dataclasses import dataclass
from pathlib import Path


@dataclass
class Config:
    """Configuration for FlowMER ecosystem analysis."""

    water_year: str = "2425"

    root_workspace: Path = Path(r"g:\FlowMER")

    flowmer_anae_rivers_path: Path = (
        root_workspace
        / r"ANAEv3_Rivers_CEWfrequency_added\Waterways_ANAE_Geofabric3\Waterways_ANAE_Geofabric3.shp"
    )

    inundation_gdb: Path = Path(r"G:\FlowMER\Cew_Inundation_2014-2025.gdb")

    # Managed Floodplain paths
    valleys_path: Path = Path(r"G:\FlowMER\CEWO_MDB_Valleys_FM2.shp")
    managed_fp_base: Path = Path(r"G:\FlowMER\Managed_Floodplain_FlowMER_2026.shp")
    basin_valleys: Path = Path(r"G:\FlowMER\CEWO_MDB_Valleys_FM2.shp")

    output_crs: str = "EPSG:3577"  # GDA_1994_Australia_Albers
    log_dir: Path = Path("log")
    scratch_workspace: Path = Path(".tmp")

    def __post_init__(self):
        self.root_workspace.mkdir(parents=True, exist_ok=True)
        self.scratch_workspace.mkdir(parents=True, exist_ok=True)
        self.output_folder = self.root_workspace / f"year_{self.water_year}"
        self.output_folder.mkdir(parents=True, exist_ok=True)
        self.output_gdb = self.root_workspace / f"FlowMER{self.water_year}BasinEvaluation.gdb"


# Instantiate config
config = Config()
