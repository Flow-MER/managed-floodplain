from __future__ import annotations

import importlib.util
import logging
from pathlib import Path

import geopandas as gpd
import numpy as np
from affine import Affine
from shapely import get_coordinates, is_valid
from shapely.geometry import LineString, Point, Polygon, box


def _load_script_module():
    script_path = Path(__file__).parents[1] / "add_to_managed_floodplain.py"
    spec = importlib.util.spec_from_file_location("add_to_managed_floodplain", script_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_warn_if_no_spatial_index_uses_fast_spatial_filter_capability(monkeypatch, caplog):
    module = _load_script_module()
    inspected_paths = []

    def read_info(path):
        inspected_paths.append(path)
        return {"capabilities": {"fast_spatial_filter": False}}

    monkeypatch.setattr(module.pyogrio, "read_info", read_info)

    with caplog.at_level(logging.WARNING):
        module._warn_if_no_spatial_index(Path("managed-floodplain.shp"))

    assert inspected_paths == [Path("managed-floodplain.shp")]
    assert "does not have a usable spatial index" in caplog.text


def test_warn_if_no_spatial_index_is_silent_when_fast_filtering_is_available(monkeypatch, caplog):
    module = _load_script_module()
    monkeypatch.setattr(
        module.pyogrio,
        "read_info",
        lambda path: {"capabilities": {"fast_spatial_filter": True}},
    )

    with caplog.at_level(logging.WARNING):
        module._warn_if_no_spatial_index(Path("managed-floodplain.gpkg"))

    assert caplog.text == ""


def test_warn_if_no_spatial_index_warns_when_gdal_cannot_inspect_layer(monkeypatch, caplog):
    module = _load_script_module()
    monkeypatch.setattr(
        module.pyogrio,
        "read_info",
        lambda path: (_ for _ in ()).throw(module.pyogrio.errors.DataSourceError("unreadable")),
    )

    with caplog.at_level(logging.WARNING):
        module._warn_if_no_spatial_index(Path("managed-floodplain.shp"))

    assert "Could not verify the spatial index" in caplog.text


def test_extract_cew_returns_geometry_without_raster_value(monkeypatch):
    module = _load_script_module()

    class FakeRaster:
        transform = Affine.identity()
        crs = "EPSG:3577"

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, band):
            assert band == 1
            return np.array([[2, 0], [0, 3]], dtype=np.uint8)

    monkeypatch.setattr(module.rasterio, "open", lambda _path: FakeRaster())

    result = module.extract_cew(Path(__file__), water_year="2425")

    assert result.columns.to_list() == ["geometry"]
    assert len(result) == 2
    assert result.crs == "EPSG:3577"


def test_reduce_precision_handles_multiple_geometries_and_repairs_invalid_input():
    module = _load_script_module()
    source = gpd.GeoDataFrame(
        {"name": ["self-crossing", "valid"]},
        geometry=[
            Polygon([(0, 0), (2.0004, 2), (0, 2), (2, 0), (0, 0)]),
            box(10.0004, 0, 11.0004, 1),
        ],
        crs="EPSG:3577",
    )

    result = module._reduce_precision(source, precision=0.001)

    assert len(result) == 2
    assert result["name"].to_list() == source["name"].to_list()
    assert result.crs == source.crs
    assert is_valid(result.geometry.array).all()
    coordinates = get_coordinates(result.geometry.array)
    assert np.allclose(coordinates, np.round(coordinates, decimals=3))


def test_geofabric_interior_points_unions_endpoint_buffers():
    module = _load_script_module()
    lines = gpd.GeoDataFrame(
        {"SegmentNo": [1, 2]},
        geometry=[
            LineString([(0, 0), (5, 0), (10, 0)]),
            LineString([(0, 10), (5, 10), (10, 10)]),
        ],
        crs="EPSG:3577",
    )

    result = module._geofabric_interior_points(lines)

    assert len(result) == 6
    assert set(result["SegmentNo"]) == {1, 2}
    assert set(zip(result.geometry.x, result.geometry.y, strict=True)) == {
        (1.0, 0.0),
        (5.0, 0.0),
        (9.0, 0.0),
        (1.0, 10.0),
        (5.0, 10.0),
        (9.0, 10.0),
    }


def test_geofabric_interior_points_accepts_reused_endpoints():
    module = _load_script_module()
    lines = gpd.GeoDataFrame(
        {"SegmentNo": [1]},
        geometry=[LineString([(0, 0), (5, 0), (10, 0)])],
        crs="EPSG:3577",
    )
    endpoints = gpd.GeoDataFrame(
        {"SegmentNo": [1, 1]},
        geometry=[Point(0, 0), Point(10, 0)],
        crs="EPSG:3577",
    )

    result = module._geofabric_interior_points(lines, endpoints)

    assert set(zip(result.geometry.x, result.geometry.y, strict=True)) == {
        (1.0, 0.0),
        (5.0, 0.0),
        (9.0, 0.0),
    }


def test_filter_rivers_by_endpoint_distance_keeps_only_two_ended_matches():
    module = _load_script_module()
    floodplain = gpd.GeoDataFrame(geometry=[box(0, 0, 100, 100)], crs="EPSG:3577")
    rivers = gpd.GeoDataFrame(
        {"SegmentNo": [1, 2, 3]},
        geometry=[
            LineString([(10, 10), (90, 90)]),
            LineString([(-40, 50), (50, 50)]),
            LineString([(-60, 50), (50, 50)]),
        ],
        crs="EPSG:3577",
    )

    retained, endpoints = module._filter_rivers_by_endpoint_distance(
        rivers,
        floodplain,
        max_distance=50,
    )

    assert retained["SegmentNo"].to_list() == [1, 2]
    assert endpoints["SegmentNo"].to_list() == [1, 1, 2, 2]
    assert len(endpoints) == 2 * len(retained)
    assert retained.crs == floodplain.crs
    assert endpoints.crs == floodplain.crs


def test_filter_rivers_by_endpoint_distance_reprojects_to_metric_crs():
    module = _load_script_module()
    floodplain = gpd.GeoDataFrame(geometry=[box(0, 0, 100, 100)], crs="EPSG:3577")
    rivers = gpd.GeoDataFrame(
        {"SegmentNo": [1]},
        geometry=[LineString([(-40, 50), (50, 50)])],
        crs="EPSG:3577",
    ).to_crs("EPSG:4326")

    retained, endpoints = module._filter_rivers_by_endpoint_distance(
        rivers,
        floodplain,
        max_distance=50,
    )

    assert retained["SegmentNo"].to_list() == [1]
    assert len(endpoints) == 2
    assert retained.crs == "EPSG:3577"
    assert endpoints.crs == "EPSG:3577"


def test_build_thiessen_creates_finite_polygons_in_input_order():
    module = _load_script_module()
    points = [Point(2, 2), Point(8, 2), Point(8, 8), Point(2, 8)]
    interior_points = gpd.GeoDataFrame(
        {"SegmentNo": [10, 20, 30, 40]},
        geometry=points,
        crs="EPSG:3577",
    )
    extent = box(0, 0, 10, 10)

    result = module._build_thiessen(interior_points, extent)

    assert len(result) == len(interior_points)
    assert result.geometry.is_valid.all()
    assert result.geometry.geom_type.eq("Polygon").all()
    assert result.geometry.union_all().equals(extent)

    polygons_by_segment = result.set_index("SegmentNo").geometry
    for segment_no, point in zip(interior_points["SegmentNo"], points, strict=True):
        assert polygons_by_segment[segment_no].covers(point)


def test_build_thiessen_drops_duplicate_sites_before_ordered_voronoi():
    module = _load_script_module()
    interior_points = gpd.GeoDataFrame(
        {"SegmentNo": [10, 99, 20, 30, 40]},
        geometry=[Point(2, 2), Point(2, 2), Point(8, 2), Point(8, 8), Point(2, 8)],
        crs="EPSG:3577",
    )
    extent = box(0, 0, 10, 10)

    result = module._build_thiessen(interior_points, extent)

    assert set(result["SegmentNo"]) == {10, 20, 30, 40}
    assert result.geometry.union_all().equals(extent)


def test_eliminate_small_slivers_handles_one_neighbour():
    module = _load_script_module()
    polygons = gpd.GeoDataFrame(
        {"name": ["keeper", "sliver"]},
        geometry=[box(0, 0, 100, 100), box(100, 0, 101, 10)],
        crs="EPSG:3577",
    )

    result = module.eliminate_small_slivers(polygons)

    assert len(result) == 1
    assert result.iloc[0]["name"] == "keeper"
    assert result.geometry.iloc[0].area == 10_010


def test_eliminate_small_slivers_keeps_isolated_sliver():
    module = _load_script_module()
    isolated = gpd.GeoDataFrame(
        {"name": ["isolated"]},
        geometry=[box(0, 0, 1, 1)],
        crs="EPSG:3577",
    )

    result = module.eliminate_small_slivers(isolated)

    assert len(result) == 1
    assert result.iloc[0]["name"] == "isolated"
    assert result.geometry.iloc[0].equals(isolated.geometry.iloc[0])


def test_valley_worker_filters_original_by_standard_valley_name(monkeypatch):
    module = _load_script_module()
    existing = gpd.GeoDataFrame(
        {"ValleyName": ["Lower Murray"], "Source": ["original"]},
        geometry=[box(0, 0, 100, 100)],
        crs="EPSG:3577",
    )
    source = gpd.GeoDataFrame(
        {"ValleyName": ["Lower Murray"]},
        geometry=[box(50, 0, 150, 100)],
        crs="EPSG:3577",
    )

    def read_file(path, **kwargs):
        if path == "managed.shp":
            assert kwargs["where"] == "ValleyName = 'Lower Murray'"
            assert "bbox" not in kwargs
        return existing.copy() if path == "managed.shp" else source.copy()

    monkeypatch.setattr(module.gpd, "read_file", read_file)

    result = module._valley_worker("Lower Murray", "source.gpkg", "managed.shp", "EPSG:3577")

    assert result is not None
    assert result.geometry.area.sum() == 5_000
    assert set(result["ValleyName"]) == {"Lower Murray"}
    assert set(result["Source"]) == {"Flow-MER"}


def test_valley_worker_returns_new_flow_mer_features_without_dissolving(monkeypatch):
    module = _load_script_module()
    existing = gpd.GeoDataFrame(
        {
            "ValleyName": ["Lower Murray", "Lower Murray"],
            "Source": ["original", "original"],
            "feature_id": [1, 2],
        },
        geometry=[box(0, 0, 100, 100), box(100, 0, 200, 100)],
        crs="EPSG:3577",
    )
    source = gpd.GeoDataFrame(
        {"ValleyName": ["Lower Murray", "Lower Murray"]},
        geometry=[box(200, 0, 250, 100), box(250, 0, 300, 100)],
        crs="EPSG:3577",
    )

    monkeypatch.setattr(
        module.gpd,
        "read_file",
        lambda path, **_kwargs: existing.copy() if path == "managed.shp" else source.copy(),
    )

    result = module._valley_worker("Lower Murray", "source.gpkg", "managed.shp", "EPSG:3577")

    assert result is not None
    assert len(result) == 2
    assert set(result["Source"]) == {"Flow-MER"}
    assert result.geometry.geom_equals(source.geometry).all()


def test_assemble_updated_floodplain_dissolves_old_and_new_flow_mer_only():
    module = _load_script_module()
    original = gpd.GeoDataFrame(
        {
            "ValleyName": ["Lower Murray", "Lower Murray", "Lower Murray"],
            "Source": ["original", "original", "Flow-MER"],
            "feature_id": [1, 2, 3],
        },
        geometry=[
            box(0, 0, 100, 100),
            box(100, 0, 200, 100),
            box(200, 0, 250, 100),
        ],
        crs="EPSG:3577",
    )
    new_by_valley = [
        gpd.GeoDataFrame(
            {"ValleyName": ["Lower Murray"], "Source": ["Flow-MER"]},
            geometry=[box(250, 0, 300, 100)],
            crs="EPSG:3577",
        ),
        gpd.GeoDataFrame(
            {"ValleyName": ["Lower Murray"], "Source": ["Flow-MER"]},
            geometry=[box(300, 0, 350, 100)],
            crs="EPSG:3577",
        ),
    ]

    result = module._assemble_updated_floodplain(original, new_by_valley, "EPSG:3577")

    unchanged = result.loc[result["Source"] == "original"].reset_index(drop=True)
    flow_mer = result.loc[result["Source"] == "Flow-MER"]
    assert unchanged["feature_id"].to_list() == [1, 2]
    assert unchanged.geometry.geom_equals(original.geometry.iloc[:2]).all()
    assert len(flow_mer) == 1
    assert flow_mer.geometry.iloc[0].equals(box(200, 0, 350, 100))


def test_assemble_updated_floodplain_keeps_flow_mer_separate_by_valley():
    module = _load_script_module()
    original = gpd.GeoDataFrame(
        {"ValleyName": ["Lower Murray", "Gwydir"], "Source": ["Flow-MER", "original"]},
        geometry=[box(0, 0, 50, 100), box(0, 200, 100, 300)],
        crs="EPSG:3577",
    )
    new_by_valley = [
        gpd.GeoDataFrame(
            {
                "ValleyName": ["Lower Murray", "Gwydir"],
                "Source": ["Flow-MER", "Flow-MER"],
            },
            geometry=[box(50, 0, 100, 100), box(100, 200, 150, 300)],
            crs="EPSG:3577",
        )
    ]

    result = module._assemble_updated_floodplain(original, new_by_valley, "EPSG:3577")

    flow_mer = result.loc[result["Source"] == "Flow-MER"].set_index("ValleyName")
    assert set(flow_mer.index) == {"Lower Murray", "Gwydir"}
    assert flow_mer.loc["Lower Murray", "geometry"].equals(box(0, 0, 100, 100))
    assert flow_mer.loc["Gwydir", "geometry"].equals(box(100, 200, 150, 300))
    original_gwydir = result.loc[result["Source"] == "original"]
    assert len(original_gwydir) == 1
    assert original_gwydir.geometry.iloc[0].equals(original.geometry.iloc[1])


def test_process_by_valley_caps_progress_width(monkeypatch):
    module = _load_script_module()
    result = gpd.GeoDataFrame(
        {"ValleyName": ["Avoca"]},
        geometry=[box(0, 0, 1, 1)],
        crs="EPSG:3577",
    )
    observed = {}

    class FakePool:
        def __init__(self, processes):
            observed["processes"] = processes

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def imap_unordered(self, _worker, valley_names):
            assert valley_names == ["Avoca"]
            return [result]

    def fake_tqdm(iterable, **kwargs):
        observed["tqdm_kwargs"] = kwargs
        return iterable

    monkeypatch.setattr(module, "Pool", FakePool)
    monkeypatch.setattr(module, "tqdm", fake_tqdm)

    results = module._process_by_valley(["Avoca"], Path("source.gpkg"), "EPSG:3577")

    assert len(results) == 1
    assert observed["tqdm_kwargs"]["ncols"] == 100
