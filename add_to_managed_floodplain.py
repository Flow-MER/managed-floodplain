# -*- coding: utf-8 -*-
"""
Add Flow-MER inundation and buffered watercourses to managed floodplain.

Workflow:
1. Buffer watered rivers by 150 m
2. Combine rivers and inundation
3. Intersect combined with valley boundaries — assigns ValleyName attribute
4. Write valley-tagged combined to a single temp GeoPackage
5. Workers erase original-floodplain overlap and return only genuinely new areas
6. Main thread appends every original managed floodplain feature exactly once

Optimised for MDB-scale (~1 M km², 25 valley sub-catchments).
"""

import logging
import tempfile
from functools import partial
from multiprocessing import Pool, cpu_count
from pathlib import Path
from typing import Any

import geopandas as gpd
import numpy as np
import pandas as pd
import pyogrio
import rasterio
from rasterio.features import shapes
from shapely import (
    get_coordinates,
    get_num_coordinates,
    get_point,
    set_precision,
    voronoi_polygons,
)
from shapely import make_valid as make_valid_vectorized
from shapely.geometry import MultiPoint, MultiPolygon, Polygon, box, shape
from shapely.validation import make_valid as make_valid_geom
from tqdm import tqdm

from config import config
from tools.logging_setup import setup_logging

logger = logging.getLogger(__name__)

_VALLEY_COL = "ValleyName"
_SOURCE_COL = "Source"
_MAX_WORKERS = max(1, cpu_count() - 1)  # Leave one core free for system responsiveness
_GRID_PRECISION = 0.001  # metres to align with ArcGIS
# CEW inundation value classification
CEW_VALS = {2, 3, 4, 6}
_MIN_NEW_POLYGON_AREA_M2 = 900


# ---------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------


def _warn_if_no_spatial_index(path: Path) -> None:
    """Warn when GDAL cannot use fast spatial filtering for a vector layer."""
    try:
        capabilities = pyogrio.read_info(path)["capabilities"]
    except (OSError, RuntimeError) as exc:
        logger.warning("Could not verify the spatial index for %s: %s", path, exc)
        return

    if not capabilities.get("fast_spatial_filter", False):
        logger.warning(
            "%s does not have a usable spatial index; spatial operations may be slow (several hours)",
            path,
        )


def extract_cew(
    inundation_raster: Path,
    water_year: str | None = None,
) -> gpd.GeoDataFrame:
    """
    Extract CEW, WOFS and Other inundation layers from the annual inundation raster.

    The complete first raster band is loaded into memory. The input filename
    stem must end with the four-character water-year identifier used in output
    names, such as ``2425``.

    Args:
        inundation_raster: Path to the classified annual inundation raster.

    Returns:
        ``None`` or gdf dataframe of annual Cew inundation polygons.
    """
    if not inundation_raster.absolute().exists():
        logging.error("Inundation raster not found: %s", inundation_raster)
        return None

    if water_year is None:
        water_year = inundation_raster.stem[-4:]

    if 1415 <= int(water_year) > 5050:
        logging.error(
            "Water year %s inferred from filename %s is outside the expected range",
            water_year,
            inundation_raster.name,
        )
        return None

    # Rasterio loads the complete first band into memory for classification.
    with rasterio.open(inundation_raster) as src:
        data = src.read(1)
        transform = src.transform
        crs = src.crs

    # Reclassify: 1 where pixel is in CEW_VALS, 0 for remainder
    # Using uint8 to save memory
    cew_mask = np.isin(data, list(CEW_VALS))
    binary_data = np.where(cew_mask, np.uint8(1), np.uint8(0))

    # Convert in-memory array directly to polygons (ignoring background 0s)
    # warning can be ignored WARNING - CPLE_AppDefined in DeprecationWarning: 'Memory' driver is deprecated since GDAL 3.11. Use 'MEM' onwards.

    geoms = [
        shape(geom)
        for geom, _value in shapes(binary_data, mask=(binary_data == 1), transform=transform)
    ]
    if not geoms:
        logging.warning(
            "No valid pixels found in raster %s. Output will be empty.", inundation_raster
        )
        return None

    gdf = gpd.GeoDataFrame(geometry=geoms, crs=crs)

    return gdf


def eliminate_small_holes(geom, threshold_area: float):
    """
    Removes holes from a polygon if they are smaller than a given area.
    # Usage
    # Assuming your CRS is in meters, 1 hectare = 10,000 square meters
    # threshold = 10000
    # gdf['geometry'] = gdf['geometry'].apply(lambda x: eliminate_small_holes(x, threshold))
    """
    if geom.is_empty:
        return geom

    if geom.geom_type == "Polygon":
        # Convert each interior ring to a polygon to check area
        new_interiors = [i for i in geom.interiors if Polygon(i).area >= threshold_area]
        return Polygon(geom.exterior, new_interiors)

    elif geom.geom_type == "MultiPolygon":
        # Recursively apply to each polygon in the collection
        return MultiPolygon([eliminate_small_holes(p, threshold_area) for p in geom.geoms])

    return geom


def _load(path, layer: str | None = None, **kwargs: Any) -> gpd.GeoDataFrame:
    """Read a layer and reproject to project CRS."""
    if layer:
        kwargs["layer"] = layer
    return gpd.read_file(path, **kwargs, engine="pyogrio").to_crs(config.output_crs)


def _clean(gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Apply make_valid and drop empty geometries."""
    logger.debug("Making geometries valid and dropping empty ones...")
    gdf = gdf.copy()
    gdf.geometry = make_valid_vectorized(
        gdf.geometry.array, method="structure", keep_collapsed=False
    )
    return gdf[~gdf.geometry.is_empty].reset_index(drop=True)


def _reduce_precision(gdf: gpd.GeoDataFrame, precision: float = 0.001) -> gpd.GeoDataFrame:
    """Reduce precision of geometry to be compatible with ArcGIS Geopackage."""
    gdf = _clean(gdf)
    gdf.geometry = set_precision(
        gdf.geometry.array,
        grid_size=precision,
        mode="valid_output",
    )
    return gdf[~gdf.geometry.is_empty].reset_index(drop=True)


def _assemble_updated_floodplain(
    original: gpd.GeoDataFrame,
    new_by_valley: list[gpd.GeoDataFrame],
    crs: str,
) -> gpd.GeoDataFrame:
    """Append new geometry while retaining every original feature unchanged."""
    assembled = gpd.GeoDataFrame(
        pd.concat([original, *new_by_valley], ignore_index=True),
        crs=crs,
    )
    # dissolve any new Flow-MER areas that are adjacent to pre-existing
    flow_mer_mask = assembled[_SOURCE_COL].eq("Flow-MER")
    unchanged = assembled.loc[~flow_mer_mask]
    flow_mer = assembled.loc[flow_mer_mask].dissolve(
        by=[_VALLEY_COL, _SOURCE_COL],
        as_index=False,
    )
    updated_fp = gpd.GeoDataFrame(
        pd.concat([unchanged, flow_mer], ignore_index=True),
        crs=crs,
    )
    return updated_fp


def eliminate_small_slivers(
    gdf: gpd.GeoDataFrame,
    threshold_hectares: float = 1.0,
    area_crs: str = "EPSG:3577",
) -> gpd.GeoDataFrame:
    """Merge small polygons into the adjacent polygon sharing the longest shared boundary.

    Uses a vectorised spatial join to assign every sliver to its best neighbour in one
    pass, then dissolves by that assignment — O(n log n) vs the previous O(n²) loop.
    A second pass catches any residual slivers created by merging.
    """
    if gdf.empty:
        return gdf.copy()

    original_crs = gdf.crs
    work = _clean(gdf.to_crs(area_crs))
    threshold_area = threshold_hectares * 10_000
    total_eliminated = 0

    for _pass in range(2):  # second pass catches residuals from first-pass merges
        work = work.reset_index(drop=True)
        is_sliver = work.geometry.area < threshold_area
        if not is_sliver.any():
            break

        slivers = work[is_sliver].copy()

        # Spatial join: each sliver → all touching polygons (slivers + keepers)
        joined = gpd.sjoin(
            slivers[["geometry"]], work[["geometry"]], how="left", predicate="intersects"
        )
        joined = joined[joined.index != joined["index_right"]]  # exclude self

        # Compute shared boundary length for each sliver–neighbour pair
        sliver_bounds = slivers.geometry.boundary
        neighbour_bounds = work.geometry.boundary

        def _best_neighbour(
            sliver_idx: int,
            _sb: gpd.GeoSeries = sliver_bounds,
            _nb: gpd.GeoSeries = neighbour_bounds,
            _slivers: gpd.GeoDataFrame = slivers,
            _joined: pd.DataFrame = joined,
        ) -> int | None:
            if sliver_idx not in _joined.index:
                return None

            candidates = np.atleast_1d(_joined.loc[sliver_idx, "index_right"])
            best, best_len = None, 0.0
            sb = _sb.iloc[_slivers.index.get_loc(sliver_idx)]
            for nb_idx in candidates:
                if pd.isna(nb_idx):
                    continue
                nb_idx = int(nb_idx)
                length = sb.intersection(_nb.iloc[nb_idx]).length
                if length > best_len:
                    best_len, best = length, nb_idx
            return best

        # Assign each sliver to its best neighbour; unmatched slivers stay as-is
        assignment = {
            idx: _best_neighbour(idx)
            for idx in tqdm(
                slivers.index, desc=f"Pass {_pass + 1}: matching slivers", unit="sliver"
            )
        }
        matched = {s: n for s, n in assignment.items() if n is not None}

        if not matched:
            break

        # Merge: union each sliver into its target neighbour
        work = work.copy()
        for sliver_idx, neighbour_idx in tqdm(
            matched.items(), desc=f"Pass {_pass + 1}: merging slivers", unit="sliver"
        ):
            work.at[neighbour_idx, "geometry"] = make_valid_geom(
                work.at[neighbour_idx, "geometry"].union(work.at[sliver_idx, "geometry"])
            )
        work = work.drop(index=list(matched.keys())).reset_index(drop=True)
        total_eliminated += len(matched)

    if total_eliminated:
        logger.info("Merged %d polygons smaller than %.2f ha", total_eliminated, threshold_hectares)

    return work.to_crs(original_crs).reset_index(drop=True)


# ---------------------------------------------------------------------
# Valley worker  (called in subprocess — no GeoDataFrame pickling)
# ---------------------------------------------------------------------


def _valley_worker(
    vname: str,
    annual_cew_path: str,
    managed_fp_path: str,
    crs: str,
) -> gpd.GeoDataFrame | None:
    """
    Process a single valley and return only its genuinely new geometry.

    Reads both combined source and original floodplain using the standard valley
    name, erases existing overlap, and returns the remaining new geometry.

    Args:
        vname:           Valley name to filter on.
        source_path:     Path to temp GeoPackage of valley-tagged combined features.
        managed_fp_path: Path to source managed floodplain shapefile.
        crs:             Target CRS string.

    Returns:
        New features outside the original floodplain, or None.
    """
    escaped_vname = vname.replace("'", "''")
    where = f"{_VALLEY_COL} = '{escaped_vname}'"

    # Read only this valley's new combined features
    annual_cew = gpd.read_file(annual_cew_path, where=where, engine="pyogrio").to_crs(crs)
    if annual_cew.empty:
        return None
    # Read only this valley's original managed floodplain records.
    orig_valley_fp = gpd.read_file(
        managed_fp_path, columns=[], where=where, engine="pyogrio"
    ).to_crs(crs)

    # --- Vectorised erase step (Shapely 2 fast union) ---
    if not orig_valley_fp.empty:
        # fp_geom = union_all(orig_valley_fp.geometry.values)
        # annual_cew["geometry"] = annual_cew.geometry.difference(fp_geom)

        annual_cew = gpd.overlay(
            annual_cew,
            orig_valley_fp,
            how="difference",
            keep_geom_type=True,
        )

        # single vectorised operation (C-accelerated in Shapely 2)
        # annual_cew["geometry"] = make_valid_vectorized(annual_cew.geometry.values)

        # drop empty results in one go
        # delete small slivers
        annual_cew = annual_cew.loc[~annual_cew.geometry.is_empty]
        annual_cew = annual_cew.loc[annual_cew.geometry.area > _MIN_NEW_POLYGON_AREA_M2].copy()

    if annual_cew.empty:
        return None
    else:
        annual_cew[_SOURCE_COL] = "Flow-MER"
    return annual_cew


# ---------------------------------------------------------------------
# Parallel driver
# ---------------------------------------------------------------------
def _process_by_valley(
    valley_names: list[str], annual_cew_path: Path, output_crs: str
) -> list[gpd.GeoDataFrame]:
    """
    Dispatch valley workers and return their genuinely new per-valley features.
    """
    worker = partial(
        _valley_worker,
        annual_cew_path=str(annual_cew_path),
        managed_fp_path=str(config.managed_fp_base),
        crs=output_crs,
    )
    workers = min(_MAX_WORKERS, len(valley_names))

    logger.info("Processing %d valleys with %d workers...", len(valley_names), workers)

    with Pool(processes=workers) as pool:
        worker_results = pool.imap_unordered(worker, valley_names)
        return [
            result
            for result in tqdm(worker_results, total=len(valley_names), ncols=100)
            if result is not None and not result.empty
        ]


def save_output(output_path: Path, data: gpd.GeoDataFrame) -> None:
    """Write a GeoDataFrame as both an ESRI Shapefile and a GeoPackage.

    ``output_path`` supplies the filename stem. The function replaces its suffix
    with ``.shp`` and ``.gpkg``; it does not create a new layer in an existing
    GeoPackage.
    """
    logger.info("Reducing geometry precision to %sm for ArcGIS compatibility...", _GRID_PRECISION)
    data = _reduce_precision(data, precision=_GRID_PRECISION)

    logger.info("Saving to %s", output_path.with_suffix(".shp"))
    data.to_file(output_path.with_suffix(".shp"), driver="ESRI Shapefile")
    logger.info("Saving to %s...", output_path.with_suffix(".gpkg"))
    data.to_file(output_path.with_suffix(".gpkg"), driver="GPKG")


def simplify_managed_floodplain(updated_fp: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """
    Simplify managed floodplain by dissolving by ValleyName and eliminating small holes.

    Args:
        updated_fp: GeoDataFrame of managed floodplain features in the output CRS.

    Returns:
        One dissolved feature per valley, with holes smaller than 1 hectare removed.
    """
    logger.info("Simplifying Managed Floodplain...")

    # dissolve to remove source boundaries
    logger.info(" - dissolve by Valley (may take 60 mins)...")
    dissolved_fp = updated_fp[["ValleyName", "geometry"]].dissolve(by="ValleyName", as_index=False)

    # eliminate tiny holes contained in polygons that are smaller than 1 ha (10,000 m²)
    size_threshold = 10000  # 1 hectare in square metres
    logger.info(" - eliminate holes smaller than %s ha...", size_threshold / 10000)
    dissolved_fp["geometry"] = dissolved_fp.geometry.apply(
        lambda geom: eliminate_small_holes(geom, threshold_area=size_threshold)
    )
    dissolved_fp["AreaHa"] = dissolved_fp.to_crs("EPSG:3577").geometry.area / 10000
    return _clean(dissolved_fp)


def _filter_rivers_by_endpoint_distance(
    rivers: gpd.GeoDataFrame,
    managed_fp: gpd.GeoDataFrame,
    max_distance: float,
    metric_crs: str = "EPSG:3577",
) -> tuple[gpd.GeoDataFrame, gpd.GeoDataFrame]:
    """Keep lines whose two terminal points are within a distance of the floodplain."""
    if rivers.crs is None:
        raise ValueError("River layer has no CRS")
    if managed_fp.crs is None:
        raise ValueError("Managed floodplain has no CRS")

    rivers_metric = rivers.to_crs(metric_crs).reset_index(drop=True)
    managed_fp_parts = (
        managed_fp.to_crs(metric_crs)[["geometry"]]
        .explode(index_parts=False, ignore_index=True)
        .loc[lambda frame: ~frame.geometry.is_empty]
    )

    non_lines = ~rivers_metric.geometry.geom_type.eq("LineString")
    if non_lines.any():
        geometry_types = sorted(rivers_metric.loc[non_lines].geometry.geom_type.unique())
        raise ValueError(f"River layer contains non-LineString geometries: {geometry_types}")

    attr_cols = [column for column in rivers_metric.columns if column != "geometry"]
    line_positions = np.repeat(np.arange(len(rivers_metric)), 2)
    endpoint_positions = np.tile([0, -1], len(rivers_metric))
    endpoint_geometry = get_point(rivers_metric.geometry.values[line_positions], endpoint_positions)
    endpoints = gpd.GeoDataFrame(
        rivers_metric.iloc[line_positions][attr_cols].reset_index(drop=True),
        geometry=endpoint_geometry,
        crs=metric_crs,
    )
    endpoints["_line_position"] = line_positions
    endpoints["_endpoint_position"] = endpoint_positions

    if endpoints.empty or managed_fp_parts.empty:
        empty_rivers = rivers_metric.iloc[0:0].copy()
        return empty_rivers, endpoints.drop(columns=["_line_position", "_endpoint_position"])

    matches = gpd.sjoin(
        endpoints[["_line_position", "_endpoint_position", "geometry"]],
        managed_fp_parts,
        how="inner",
        predicate="dwithin",
        distance=max_distance,
    )
    matched_endpoint_indices = matches.index.unique()
    matched_endpoints = endpoints.loc[matched_endpoint_indices]
    matched_counts = matched_endpoints.groupby("_line_position")["_endpoint_position"].nunique()
    retained_positions = matched_counts[matched_counts == 2].index.to_numpy()

    retained_rivers = rivers_metric.iloc[retained_positions].reset_index(drop=True)
    retained_endpoints = endpoints.loc[endpoints["_line_position"].isin(retained_positions)].drop(
        columns=["_line_position", "_endpoint_position"]
    )
    return retained_rivers, retained_endpoints.reset_index(drop=True)


def _geofabric_interior_points(
    geofabric_clipped: gpd.GeoDataFrame,
    geofabric_endpoints: gpd.GeoDataFrame | None = None,
) -> gpd.GeoDataFrame:
    """Extract interior points from clipped geofabric lines for Voronoi generation.

    Builds all vertices, removes endpoints (buffered 1 m), then adds back the
    intersection points where endpoint buffers cross the lines — giving clean
    interior-only seed points.
    """
    attr_cols = [c for c in geofabric_clipped.columns if c != "geometry"]
    attrs_df = geofabric_clipped[attr_cols].reset_index(drop=True)

    # Vectorised coordinate extraction — one numpy array for all lines
    all_xy = get_coordinates(geofabric_clipped.geometry.values)  # (N, 2)
    counts = get_num_coordinates(geofabric_clipped.geometry.values)  # coords per line

    # Build row index for each coordinate so attrs can be broadcast
    row_idx = np.repeat(np.arange(len(geofabric_clipped)), counts)

    # Endpoint mask: first and last coord of each line
    offsets = np.concatenate([[0], np.cumsum(counts)])
    is_endpoint = np.zeros(len(all_xy), dtype=bool)
    is_endpoint[offsets[:-1]] = True  # first coord of each line
    is_endpoint[offsets[1:] - 1] = True  # last coord of each line

    interior_xy = all_xy[~is_endpoint]
    interior_idx = row_idx[~is_endpoint]

    geofabric_points = gpd.GeoDataFrame(
        attrs_df.iloc[interior_idx].reset_index(drop=True),
        geometry=gpd.points_from_xy(interior_xy[:, 0], interior_xy[:, 1]),
        crs=geofabric_clipped.crs,
    )
    if geofabric_endpoints is None:
        endpoint_xy = all_xy[is_endpoint]
        endpoint_idx = row_idx[is_endpoint]
        geofabric_endpoints = gpd.GeoDataFrame(
            attrs_df.iloc[endpoint_idx].reset_index(drop=True),
            geometry=gpd.points_from_xy(endpoint_xy[:, 0], endpoint_xy[:, 1]),
            crs=geofabric_clipped.crs,
        )
    elif geofabric_endpoints.crs != geofabric_clipped.crs:
        geofabric_endpoints = geofabric_endpoints.to_crs(geofabric_clipped.crs)

    # Buffer + dissolve endpoints to create perimeter line for snap points
    endpoints_buffered = geofabric_endpoints.geometry.buffer(1).union_all()

    # Add intersection points where endpoint buffer perimeters cross the lines
    buffer_boundary = gpd.GeoDataFrame(
        geometry=[endpoints_buffered.boundary],
        crs=geofabric_clipped.crs,
    )
    snap_points = gpd.overlay(
        geofabric_clipped,
        buffer_boundary,
        how="intersection",
        keep_geom_type=False,
        make_valid=True,
    )
    snap_points = snap_points.explode(index_parts=False, ignore_index=True)
    snap_points = snap_points.loc[snap_points.geometry.geom_type == "Point"].copy()

    interior = _clean(pd.concat([geofabric_points, snap_points], ignore_index=True))
    return interior


def _build_thiessen(interior_points: gpd.GeoDataFrame, extend_to) -> gpd.GeoDataFrame:
    """Build finite Thiessen polygons in point order, dissolved by SegmentNo."""
    if interior_points.empty:
        return gpd.GeoDataFrame(columns=interior_points.columns, crs=interior_points.crs)

    duplicate_sites = interior_points.geometry.duplicated(keep="first")
    if duplicate_sites.any():
        logger.warning(
            " - Removed %d duplicate Voronoi sites; retained the first SegmentNo at each site",
            int(duplicate_sites.sum()),
        )
        interior_points = interior_points.loc[~duplicate_sites].reset_index(drop=True)

    sites = MultiPoint(interior_points.geometry.to_list())
    result = voronoi_polygons(sites, extend_to=extend_to, ordered=True)
    polygons = list(result.geoms)
    if len(polygons) != len(interior_points):
        raise ValueError(
            f"Created {len(polygons)} Voronoi polygons for {len(interior_points)} interior points"
        )

    thiessen = gpd.GeoDataFrame(
        interior_points.drop(columns="geometry").reset_index(drop=True),
        geometry=polygons,
        crs=interior_points.crs,
    )
    thiessen.geometry = thiessen.geometry.intersection(extend_to)
    thiessen = _clean(thiessen)

    if "SegmentNo" in thiessen.columns:
        thiessen = thiessen.dissolve(by="SegmentNo", as_index=False)

    return _clean(thiessen)


def segment_managed_floodplain_by_anae_rivers(
    simplified_fp: gpd.GeoDataFrame, flowmer_anae_rivers_path: Path, output_crs: str
) -> tuple[gpd.GeoDataFrame, gpd.GeoDataFrame]:
    """Divide Managed Floodplain into Geofabric segments using Thiessen/Voronoi polygons.

    Returns:
        Tuple of (managed_fp_geofabric, thiessen_dissolved) so the caller controls I/O.
    """

    if simplified_fp.crs is None:
        raise ValueError("Managed floodplain has no CRS")

    simplified_fp = simplified_fp.to_crs(output_crs)
    geofabric_crs = pyogrio.read_info(flowmer_anae_rivers_path)["crs"]
    if geofabric_crs is None:
        raise ValueError("ANAE river layer has no CRS")

    logger.info(" - Reading geofabric features masked to simplified floodplain...")
    managed_fp_mask = simplified_fp.to_crs(geofabric_crs).geometry.union_all()
    geofabric = gpd.read_file(
        flowmer_anae_rivers_path,
        mask=managed_fp_mask,
        columns=["SegmentNo"],
        engine="pyogrio",
    )
    features_read = len(geofabric)

    # this is a pragmatic filter to only include river segments that have both start and end points on the managed floodplain
    # this reduces the complexity of the thiessen polygons while keeping the waterways of the floodplain
    # other approaches using buffers were trialled but were too slow and intensive (many hours to process).

    endpoint_distance = 50
    logger.info(
        " - Retaining rivers with both endpoints within %s m of the floodplain",
        endpoint_distance,
    )
    geofabric, geofabric_endpoints = _filter_rivers_by_endpoint_distance(
        geofabric,
        simplified_fp,
        max_distance=endpoint_distance,
        metric_crs=config.output_crs,
    )

    logger.info(
        " - Retained %d of %d geofabric features with both endpoints near the floodplain",
        len(geofabric),
        features_read,
    )

    geofabric = _clean(geofabric)

    logger.info(" - Creating interior points along river lines...")
    interior_points = _geofabric_interior_points(geofabric, geofabric_endpoints)

    logger.info(" - Creating Thiessen polygons from interior points...")
    thiessen_dissolved = _build_thiessen(interior_points, box(*simplified_fp.total_bounds))

    logger.info(" - Intersecting Managed Floodplain with Thiessen segments...")
    managed_fp_geofabric = gpd.overlay(
        simplified_fp, thiessen_dissolved, how="intersection", keep_geom_type=True
    )
    managed_fp_geofabric = _clean(eliminate_small_slivers(managed_fp_geofabric))
    managed_fp_geofabric["AreaHa"] = managed_fp_geofabric.to_crs("EPSG:3577").geometry.area / 10000

    return managed_fp_geofabric, thiessen_dissolved


# ---------------------------------------------------------------------
# Main workflow
# ---------------------------------------------------------------------


def update_managed_floodplain(
    year: str,
    orig_managed_fp: Path,
    inundation_gdb: Path,
    annual_cew_raster: Path,
    valleys_path: Path,
    output_crs: str = "EPSG:3577",
) -> gpd.GeoDataFrame | None:
    """Add the current year's inundation and buffered rivers to managed floodplain."""
    logger.info("Adding any new watered areas to the Managed Floodplain...")
    logger.info(" - Loading valley boundaries...")
    valleys = _load(valleys_path)

    logger.info(" - Loading original Managed Floodplain...")
    original_fp = _load(orig_managed_fp)

    logger.info(" - Loading and buffering watered rivers...")
    rivers = _load(inundation_gdb, f"WaterCoursesWatered_Geofabricv3_{year}", columns=[])
    rivers["geometry"] = rivers.geometry.buffer(150, cap_style=2, join_style=3)

    logger.info(" - Converting inundation raster to Cew polygons - values %s...", CEW_VALS)
    inundation = extract_cew(annual_cew_raster, year)

    logger.info(" - Combining rivers and inundation...")
    annual_cew = gpd.GeoDataFrame(
        pd.concat([rivers, inundation], ignore_index=True),
        crs=config.output_crs,
    )

    logger.info(" - Intersecting combined features with valley boundaries...")
    annual_cew = gpd.overlay(
        annual_cew,
        valleys[[_VALLEY_COL, "geometry"]],
        how="intersection",
        keep_geom_type=True,
    )
    valley_names = annual_cew[_VALLEY_COL].dropna().astype(str).unique().tolist()
    original_names = set(original_fp[_VALLEY_COL].dropna().astype(str))
    boundary_names = set(valleys[_VALLEY_COL].dropna().astype(str))
    if original_names != boundary_names:
        logger.warning(
            " - Valley label mismatch: only in original=%s; only in boundaries=%s. "
            "Original polygons will be retained independently of these labels.",
            sorted(original_names - boundary_names),
            sorted(boundary_names - original_names),
        )
    logger.info(
        " - Dispatching %d valleys with new source features...",
        len(valley_names),
    )

    if annual_cew.empty:
        logger.warning("No new areas from annual cew; returning the original Managed Floodplain")
        return original_fp

    with tempfile.TemporaryDirectory() as tmp:
        cew_path = Path(tmp) / "annual_cew.gpkg"
        logger.info(" - Writing combined source to temp file...")
        annual_cew.to_file(cew_path, driver="GPKG")

        results = _process_by_valley(valley_names, cew_path, output_crs)

    if not results:
        logger.info("All new annual CEW geometry was already inside the original floodplain")
        return original_fp

    logger.info(" - Assembling %d valleys...", len(results))
    updated_fp = _assemble_updated_floodplain(original_fp, results, output_crs)
    updated_fp = _clean(updated_fp)
    updated_fp["AreaHa"] = updated_fp.geometry.area / 10_000
    return updated_fp


def main():
    """Run the update, simplification, and ANAE segmentation workflow."""
    setup_logging(config.log_dir, "AddToManagedFloodplain")

    year = config.water_year

    # validate inputs exist
    if not config.inundation_gdb.exists():
        logger.error("Inundation GDB not found: %s", config.inundation_gdb)
        return
    if not config.flowmer_anae_rivers_path.exists():
        logger.error("ANAE rivers path not found: %s", config.flowmer_anae_rivers_path)
        return
    if not config.annual_cew_raster.exists():
        logger.error("Annual Cew inundation raster not found: %s", config.annual_cew_raster)
        return
    if not config.valleys_path.exists():
        logger.error("Valley boundaries not found: %s", config.valleys_path)
        return
    if not config.managed_fp_base.exists():
        logger.error("Base Managed Floodplain not found: %s", config.managed_fp_base)
        return
    _warn_if_no_spatial_index(config.managed_fp_base)

    logger.info("Processing water year %s", year)

    ###########################################################
    # Add any new inundation to the Managed Floodplain
    ###########################################################

    output_path = config.output_folder / "Managed_Floodplain.shp"
    if output_path.exists():
        logger.warning("Output exists. Loading cached result  %s...", output_path)
        updated_fp = _load(output_path)
        # debug save_output(output_path, updated_fp)
    else:
        logger.info("Updating Managed Floodplain...")
        updated_fp = update_managed_floodplain(
            year,
            config.managed_fp_base,
            config.inundation_gdb,
            config.annual_cew_raster,
            config.valleys_path,
            config.output_crs,
        )
        if updated_fp is None:
            return
        save_output(output_path, updated_fp)

    ###########################################################
    # Simplify the Managed Floodplain to Valley x Source
    ###########################################################

    output_path = config.output_folder / "Managed_Floodplain_simplified.shp"
    if output_path.exists():
        logger.warning("Output exists. Loading cached result %s...", output_path)
        simplified_fp = _load(output_path)
        # debug save_output(output_path, simplified_fp)
    else:
        logger.info("Simplifying Managed Floodplain...")
        simplified_fp = simplify_managed_floodplain(updated_fp)
        if simplified_fp is None or simplified_fp.empty:
            logger.warning("Simplified Managed Floodplain is empty — skipping save and aborting")
            return
        save_output(output_path, simplified_fp)
        del updated_fp

    ###########################################################
    # Segment the managed floodplain by geofabric segments
    ###########################################################

    output_path = config.output_folder / "Managed_Floodplain_geofabric.shp"
    thiessen_path = config.output_folder / "MF_thiessen.shp"
    if output_path.exists() and thiessen_path.exists():
        logger.warning("Output exists. Delete %s to recompute.  Skipping...", output_path)
        # debug managed_fp_geofabric = _load(output_path)
        # debug save_output(output_path, managed_fp_geofabric)
    else:
        logger.info("Segmenting Managed Floodplain by Geofabric...")
        managed_fp_geofabric, thiessen = segment_managed_floodplain_by_anae_rivers(
            simplified_fp, config.flowmer_anae_rivers_path, config.output_crs
        )
        if managed_fp_geofabric is None or managed_fp_geofabric.empty:
            logger.warning(
                "Geofabric segmented Managed Floodplain is empty — skipping save and aborting"
            )
            return
        logger.info("Saving thiessen polygons to %s", thiessen_path)
        thiessen.to_file(thiessen_path, driver="ESRI Shapefile")

        save_output(output_path, managed_fp_geofabric)

    logger.info("Managed Floodplain update process complete")


# ---------------------------------------------------------------------

if __name__ == "__main__":
    main()
