import datetime
import logging
import sys
import zipfile
from pathlib import Path

import arcpy
from ckanio import CKANClient, CKANResource
from logging_setup import setup_logging

# Add the parent directory (my_project) to sys.path
sys.path.append(str(Path(__file__).resolve().parent.parent))

from config import config

logger = logging.getLogger(__name__)

DATASET_SLUG = "flow-mer-mdb-managed-floodplain"
DATA_CONTACT_EMAIL = "CEWHScience@dcceew.gov.au"


class FIleData:
    def __init__(self, file, desc, format):
        self.file = file
        self.desc = desc
        self.format = format


def upload_resource_to_ckan(file, name, desc, ext):
    if file.exists():
        logger.info(f"Uploading {file} to CKAN")
        with CKANClient.from_env() as ckan:
            ckan.upsert_resource_file(
                dataset_slug=DATASET_SLUG,
                file_or_url=str(file),
                match=name,
                metadata=CKANResource(
                    name=name,
                    description=f"v.{datetime.datetime.now().strftime('%Y-%m-%d')} {desc}",
                    format=ext,
                    restricted={"level": "public"},
                ),
            )


def main():

    setup_logging(config.log_dir, "AddToManagedFloodplain")
    files = ["Managed_Floodplain", "Managed_Floodplain_simplified", "Managed_Floodplain_geofabric"]
    desc = [
        "Full complexity including data sources",
        "Simplified by removing data source and dissolving polygon boundaries within valleys. Eliminated gaps (holes) smaller than 1 hectare.  These simplifications dramatically reduce the polygon complexity while keeping the same outer spatial extent/footprint.",
        "Segmented to Geofabric SegmentNo",
    ]

    for i, file_stem in enumerate(files):
        # check if exists as shapefile
        logger.info(f"Checking for {file_stem}")
        shapefile = config.output_folder / f"{file_stem}.shp"
        name = file_stem.replace("_", " ")
        if shapefile.exists():
            logger.info(f"Found shapefile {shapefile}")
            arcpy.RepairGeometry_management(
                shapefile, delete_null="DELETE_NULL", validation_method="OGC"
            )
            arcpy.AddSpatialIndex_management(shapefile)

            # zip all components of the shapefile to filename_shp.zip
            zip_file = shapefile.with_name(f"{shapefile.stem}_shp.zip".lower())

            with zipfile.ZipFile(zip_file, "w") as zipf:
                for ext in [".shp", ".shx", ".dbf", ".prj", ".sbn", ".sbx"]:
                    file_path = shapefile.with_suffix(ext)
                    if file_path.exists():
                        zipf.write(file_path, arcname=file_path.name)


            upload_resource_to_ckan(zip_file, name, desc[i], "shp")
        gpkg = config.output_folder / f"{file_stem}.gpkg"
        if gpkg.exists():
            logger.info(f"Found geopackage {gpkg}")
            upload_resource_to_ckan(gpkg, f"{name} .gpkg", desc[i], "gpkg")


if __name__ == "__main__":
    main()
