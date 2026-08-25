# Managed Floodplain

## Purpose

This repository updates the Managed Floodplain for a Flow-MER water year in the Murray-Darling Basin. It combines annual inundation mapping with watered ANAE river features, identifies only area that is genuinely new relative to the existing Managed Floodplain, and assigns the result to valley and river-segment units for ecological analysis.  The outputs are further segmented into Geofabric v3 river segments identified by Geofabric `SegmentNo`.

The workflow preserves every original Managed Floodplain feature and appends new Flow-MER features. It is intended for a spatial analysis team that can inspect and quality-check the outputs before using them in ecological reporting.

## Processing workflow

1. Read the valley boundaries and the existing Managed Floodplain, reprojecting them to GDA94 / Australian Albers (`EPSG:3577`).
2. Read the water-year watered-watercourse layer and buffer each line by 150 m.
3. Combine the buffered watercourses with the annual inundation polygons.
4. Intersect the combined features with valley boundaries.
5. For each valley, erase overlap with the original Managed Floodplain and retain only new geometry. Valleys are processed in parallel.
6. Append the new features to the original features and calculate `Area_Ha`.
7. Dissolve by `ValleyName` and remove holes smaller than 1 hectare.
8. Segment to `Geofabric` SegmentNo by selecting ANAE Geofabric river lines whose two endpoints are within 50 m of the simplified floodplain (to reduce artifacts from rivers that are only partially represented), generate Thiessen polygons from their interior vertices, and intersect those segments with the floodplain.

## Data

### Required inputs

Paths are configured in [`config.py`](config.py) and should be changed for the local data environment before running:

| Input | Expected content |
| --- | --- |
| `valleys_path` | Valley polygons containing `ValleyName` ([Link to source](https://data.flow-mer.org.au/dataset/cewh-mdb-valleys)) |
| `managed_fp_base` | Existing Managed Floodplain polygons containing `ValleyName` ([Link to source](https://data.flow-mer.org.au/dataset/flow-mer-mdb-managed-floodplain))|
| `inundation_gdb` | File geodatabase containing `WaterCoursesWatered_Geofabricv3_<year>`  ([Link to source](https://data.flow-mer.org.au/dataset/annual-inundation-extent-of-commonwealth-environmental-water)) |
| `annual_inundation_raster` | Raster (tif) containing the annual inundation  `Inundation<year>.tif` ([Link to source](https://data.flow-mer.org.au/dataset/annual-inundation-extent-of-commonwealth-environmental-water)) |
| `flowmer_anae_rivers_path` | ANAE river lines containing `SegmentNo` ([Link to source](https://data.flow-mer.org.au/dataset/anae-waterways))|

All spatial layers must have a valid CRS. The configured output CRS is `EPSG:3577`, whose units are metres and therefore support the 150 m buffer, 50 m endpoint test, and hectare calculations.
The `annual_inundation_raster` is read from a .tiff file and not from `inundation_gdb` because open source tools may not reliably read grid data from Esri GDB

### TODO
Change workflow to remove legacy Annual Flow-MER geodatabase `<root_workspace>/FlowMER<year>BasinEvaluation.gdb`

### Outputs

Outputs are written to an annual folder `<root_workspace>/year_<water_year>` in both Shapefile and GeoPackage form where applicable as both formats are used for sharing data products on the [Flow-MER Data Portal](https://data.flow-mer.org.au/dataset/flow-mer-mdb-managed-floodplain):

- `Managed_Floodplain.shp` and `.gpkg`: original features plus new Flow-MER areas, with `Area_Ha`.
- `Managed_Floodplain_simplified.shp` and `.gpkg`: dissolved valley-level floodplain with small holes removed.
- `Managed_Floodplain_geofabric.shp` and `.gpkg`: floodplain segmented by ANAE river-derived Thiessen units, with `AreaHa`.
- `MF_thiessen.shp`: finite Thiessen polygons used for the ANAE segmentation.
- `log/`: processing logs created by the logging setup.

The script reuses existing output files as caches. Delete the relevant output file(s) when inputs or configuration change and a stage must be recomputed.

Data outputs are subject to manual QA\QC before loading to the [Flow-MER Data Portal](https://data.flow-mer.org.au/dataset/flow-mer-mdb-managed-floodplain).

## Processing Environment

Install the project and development dependencies in an environment with GeoPandas and its GDAL/pyogrio dependencies available. The declared project dependencies cover the numerical and geometry libraries, while the spatial I/O stack may need to be supplied by a geospatial distribution such as conda or ArcGIS Pro.

Python 3.13.13 (but should work with other recent versions)

install dependencies defined in `pyproject.toml`

```bash
pip install .
```

or to install development environment including test harness

```bash
pip install -e .[dev]
```

### Execution

From the repository root:

```bash
python add_to_managed_floodplain.py
```

Set `water_year` and the input paths in [`_config.py`](_config.py) first. The current defaults refer to a Windows `G:\FlowMER` workspace and water year `2425`; they are project-specific rather than portable defaults.

### Processing time

Strap in for a few hours.  The initial valley processing takes ~ 1 hour on Ryzen 9950.
Alignement with the geofabric segments (Thiessen Polygons) also over 1 hour

## Quality checks and interpretation

Reviewers should confirm CRS, valley labels, feature counts, total area, and any warnings about valley-label mismatches. The 150 m river buffer, 50 m endpoint tolerance, 1 hectare hole/sliver thresholds, and endpoint-based ANAE selection are analytical assumptions, not universal ecological standards. Validate them against the study design and source-data lineage before publication.

## Scope and limitations

This is a project-specific geospatial processing workflow, not a packaged production service. It expects the named Flow-MER schema and local file layout, uses multiprocessing for valley processing, and writes legacy Shapefile outputs with their field-name and type limitations. Keep the original and intermediate outputs for provenance, and document any changes to configuration or thresholds in the analysis record.

## Contact

- Dr Shane Brooks
- [shane@brooks.eco](mailto:shane@brooks.eco)
- [brooks.eco](https://brooks.eco)

![Brooks.eco logo](logoBrooks.png "Brooks Ecology & Technology")