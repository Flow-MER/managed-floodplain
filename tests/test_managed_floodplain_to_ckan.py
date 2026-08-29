import importlib.util
import sys
import types
from pathlib import Path


def _load_module(monkeypatch, output_folder):
    fake_config = types.SimpleNamespace(
        config=types.SimpleNamespace(log_dir=output_folder, output_folder=output_folder)
    )
    fake_arcpy = types.SimpleNamespace(
        RepairGeometry_management=lambda *args, **kwargs: None,
        AddSpatialIndex_management=lambda *args, **kwargs: None,
    )
    fake_ckanio = types.SimpleNamespace(
        CKANClient=object,
        CKANResource=lambda **kwargs: kwargs,
    )
    fake_logging_setup = types.SimpleNamespace(setup_logging=lambda *args: None)
    monkeypatch.setitem(sys.modules, "arcpy", fake_arcpy)
    monkeypatch.setitem(sys.modules, "ckanio", fake_ckanio)
    monkeypatch.setitem(sys.modules, "logging_setup", fake_logging_setup)
    monkeypatch.setitem(sys.modules, "config", fake_config)

    module_path = Path(__file__).parents[1] / "tools" / "managed_floodplain_to_ckan.py"
    spec = importlib.util.spec_from_file_location("managed_floodplain_to_ckan", module_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_main_uploads_three_shapefiles_and_three_geopackages(monkeypatch, tmp_path):
    module = _load_module(monkeypatch, tmp_path)
    names = [
        "Managed_Floodplain",
        "Managed_Floodplain_simplified",
        "Managed_Floodplain_geofabric",
    ]
    for name in names:
        (tmp_path / f"{name}.shp").touch()
        (tmp_path / f"{name}.gpkg").touch()

    uploads = []
    monkeypatch.setattr(
        module,
        "upload_resource_to_ckan",
        lambda file, name, desc, ext: uploads.append((file, name, desc, ext)),
    )

    module.main()

    assert len(uploads) == 6
    assert [upload[0].name for upload in uploads] == [
        "managed_floodplain_shp.zip",
        "Managed_Floodplain.gpkg",
        "managed_floodplain_simplified_shp.zip",
        "Managed_Floodplain_simplified.gpkg",
        "managed_floodplain_geofabric_shp.zip",
        "Managed_Floodplain_geofabric.gpkg",
    ]


def test_upload_resource_to_ckan_builds_versioned_metadata(monkeypatch, tmp_path):
    module = _load_module(monkeypatch, tmp_path)
    resource_file = tmp_path / "managed_floodplain.gpkg"
    resource_file.touch()
    metadata = []

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

        def upsert_resource_file(self, **kwargs):
            metadata.append(kwargs["metadata"])

    monkeypatch.setattr(module, "CKANClient", types.SimpleNamespace(from_env=FakeClient))

    module.upload_resource_to_ckan(resource_file, "Managed Floodplain", "full complexity", "gpkg")

    assert metadata[0]["description"].startswith("v.")
    assert metadata[0]["description"].endswith(" full complexity")
