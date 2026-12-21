"""Exercise the IFC tools with a temporary model. Requires local IfcOpenShell and Bash."""

import asyncio
import json
import math
import os
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory

import ifcopenshell
import ifcopenshell.geom
from ifcopenshell.guid import new
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tools


class LocalSession:
  def __init__(self, workdir, isolated_python=False):
    self.workdir = workdir
    self.isolated_python = isolated_python

  def time_left(self):
    return None

  async def exec(self, command, timeout_sec):
    python = shlex.quote(Path(sys.executable).as_posix())
    flags = " -I -S" if self.isolated_python else ""
    script = self.workdir / "command.sh"
    script.write_text(f'python3() {{ {python}{flags} "$@"; }}\n{command}', encoding="utf-8", newline="\n")
    process = subprocess.run(
        [os.environ.get("IFC_CHECK_BASH", "bash"), script.name], cwd=self.workdir,
        capture_output=True, encoding="utf-8", timeout=timeout_sec,
    )
    return {"exit_code": process.returncode, "output": process.stdout + process.stderr}


ELEMENTS = [
    {"name": "Wall A", "entity_type": "IfcWall", "x": 1, "y": -2, "z": 0.25, "length": 4, "width": 0.3, "height": 2.8},
    {"name": "Wall B", "entity_type": "IfcWall", "x": -7, "y": 9, "z": 1, "length": 2, "width": 0.4, "height": 3},
    {"name": "Slab", "entity_type": "IfcSlab", "x": 3, "y": 2, "z": -0.5, "length": 7, "width": 5, "height": 0.5},
    {"name": "Beam", "entity_type": "IfcBeam", "x": 1, "y": 2, "z": 3, "length": 4, "width": 0.4, "height": 0.6},
    {"name": "Column", "entity_type": "IfcColumn", "x": 0, "y": 0, "z": 0, "length": 0.4, "width": 0.7, "height": 3.2},
    {"name": "Equipment", "entity_type": "IfcBuildingElementProxy", "x": -1, "y": 3, "z": 0, "length": 1, "width": 2, "height": 3},
]


def verify_geometry(path):
  model = ifcopenshell.open(str(path))
  assert model.schema == "IFC4"
  project, = model.by_type("IfcProject")
  site, = project.IsDecomposedBy[0].RelatedObjects
  building, = site.IsDecomposedBy[0].RelatedObjects
  storey, = building.IsDecomposedBy[0].RelatedObjects
  assert site.is_a("IfcSite") and building.is_a("IfcBuilding") and storey.is_a("IfcBuildingStorey")
  metre, = project.UnitsInContext.Units
  assert metre.UnitType == "LENGTHUNIT" and metre.Name == "METRE" and metre.Prefix is None
  actual = {element.Name: element for element in model.by_type("IfcElement")}
  assert len(actual) == len(ELEMENTS)

  settings = ifcopenshell.geom.settings()
  settings.set("use-world-coords", True)
  for spec in ELEMENTS:
    element = actual[spec["name"]]
    assert element.is_a() == spec["entity_type"]
    assert element.ContainedInStructure[0].RelatingStructure == storey
    assert element.ObjectPlacement.PlacementRelTo == storey.ObjectPlacement
    shape = ifcopenshell.geom.create_shape(settings, element)
    vertices = np.asarray(shape.geometry.verts).reshape(-1, 3)
    assert len(vertices) >= 8 and len(shape.geometry.faces) >= 36
    low, high = vertices.min(axis=0), vertices.max(axis=0)
    np.testing.assert_allclose(low, [spec[axis] for axis in ("x", "y", "z")], atol=1e-8, rtol=0)
    np.testing.assert_allclose(high - low, [spec[dim] for dim in ("length", "width", "height")], atol=1e-8, rtol=0)
  return model, actual["Wall A"], storey


def add_properties(model, element):
  properties = [model.create_entity("IfcPropertySingleValue", Name=name, NominalValue=model.create_entity(kind, value))
                for name, kind, value in (("Status", "IfcLabel", "Checked"), ("LongNote", "IfcText", "x" * 900))]
  pset = model.create_entity("IfcPropertySet", GlobalId=new(), Name="Pset_Check", HasProperties=properties)
  model.create_entity("IfcRelDefinesByProperties", GlobalId=new(), RelatedObjects=[element], RelatingPropertyDefinition=pset)


async def check(workdir):
  registered = {item["function"]["name"] for item in tools.schemas()}
  assert {"ifc_info", "ifc_read", "ifc_create"} <= registered
  ctx = tools.Ctx(LocalSession(workdir), reserve_sec=0)

  async def call(tool, **args):
    output = await tools.run(ctx, tool, args)
    try:
      return json.loads(output)
    except json.JSONDecodeError as exc:
      raise AssertionError(f"Expected a JSON response from {tool}, got {output!r}") from exc

  async def expect_error(tool, expected, **args):
    output = await tools.run(ctx, tool, args)
    assert output.startswith("error:") and expected in output, output

  path = "IFC drafts/model's geometry.ifc"
  created = await call("ifc_create", output_path=path, elements=ELEMENTS)
  assert created["schema"] == "IFC4" and created["element_count"] == len(ELEMENTS)
  assert Path(created["path"]) == Path(path)
  model, wall, storey = verify_geometry(workdir / path)
  add_properties(model, wall)
  model.write(str(workdir / path))

  summary = await call("ifc_info", path=path)
  assert summary["schema"] == "IFC4" and summary["length_unit"]["name"] == "METRE"
  assert summary["storeys"][0]["elevation"] == 0.0
  assert summary["storeys"][0]["global_id"] == storey.GlobalId
  assert summary["element_counts"] == dict(IfcWall=2, IfcSlab=1, IfcBeam=1, IfcColumn=1, IfcBuildingElementProxy=1)

  first = await call("ifc_read", path=path, entity_type="IfcWall", limit=1)
  assert first["returned"] == 1 and first["has_more"] and first["next_offset"] == 1
  second = await call("ifc_read", path=path, entity_type="IfcWall", limit=1, offset=first["next_offset"])
  assert second["returned"] == 1 and not second["has_more"] and second["next_offset"] is None
  assert all(row["ifc_class"] == "IfcWall" for row in first["elements"] + second["elements"])
  assert first["elements"][0]["global_id"] != second["elements"][0]["global_id"]
  lookup = await call("ifc_read", path=path, global_id=wall.GlobalId)
  found, = lookup["elements"]
  assert found["name"] == "Wall A" and found["global_id"] == wall.GlobalId
  assert found["container"]["global_id"] == storey.GlobalId
  assert found["position"]["coordinates"] == [1, -2, 0.25]
  assert found["position"]["length_unit"]["name"] == "METRE"
  assert "ObjectPlacement chain" in found["position"]["coordinate_system"]
  assert found["property_sets"]["Pset_Check"]["Status"] == "Checked"
  assert len(found["property_sets"]["Pset_Check"]["LongNote"]) < 900
  assert "property_sets" in found["truncated_fields"]
  assert (await call("ifc_read", path=path, entity_type="IfcWall", offset=2))["elements"] == []

  # Placement coordinates must include translations of parent objects, even when Elevation is unset.
  storey.ObjectPlacement.RelativePlacement.Location.Coordinates = (10.0, 20.0, 7.0)
  storey.Elevation = None
  model.by_type("IfcProject")[0].UnitsInContext = None
  model.write(str(workdir / "missing metadata.ifc"))
  summary = await call("ifc_info", path="missing metadata.ifc")
  assert summary["length_unit"] == {"status": "unspecified"}
  assert summary["storeys"][0]["elevation"] is None and summary["storeys"][0]["elevation_status"] == "unspecified"
  record, = (await call("ifc_read", path="missing metadata.ifc", global_id=wall.GlobalId))["elements"]
  assert record["position"]["coordinates"] == [11, 18, 7.25]
  assert record["position"]["length_unit"] == {"status": "unspecified"}

  (workdir / "broken.ifc").write_text("not an IFC model", encoding="utf-8")
  await expect_error("ifc_info", "not found", path="absent.ifc")
  await expect_error("ifc_read", "damaged or unreadable", path="broken.ifc")
  await expect_error("ifc_info", "ending in .ifc", path="bad.txt")
  await expect_error("ifc_read", "Unknown IFC class", path=path, entity_type="IfcUnknown")
  await expect_error("ifc_read", "not an IFC element class", path=path, entity_type="IfcBuildingStorey")
  await expect_error("ifc_read", "not found", path=path, global_id=new())
  await expect_error("ifc_read", "offset must be", path=path, offset=-1)
  await expect_error("ifc_read", "limit must be", path=path, limit=0)

  original = (workdir / path).read_bytes()
  for change, expected in (
      ({"entity_type": "IfcDoor"}, "unsupported IFC class"),
      ({"width": 0}, "width must be positive"),
      ({"height": -1}, "height must be positive"),
      ({"x": math.nan}, "finite numbers"),
      ({"length": math.inf}, "finite numbers"),
      ({"y": True}, "y must be a finite number"),
  ):
    await expect_error("ifc_create", expected, output_path=path, elements=[ELEMENTS[0], {**ELEMENTS[1], **change}])
    assert (workdir / path).read_bytes() == original
  await expect_error("ifc_create", "ending in .ifc", output_path="not-ifc.txt", elements=ELEMENTS)
  (workdir / "parent-file").write_text("file", encoding="utf-8")
  await expect_error("ifc_create", "failed", output_path="parent-file/invalid.ifc", elements=ELEMENTS)

  isolated = tools.Ctx(LocalSession(workdir, isolated_python=True), reserve_sec=0)
  for tool, args in (("ifc_info", {"path": path}), ("ifc_read", {"path": path}),
                     ("ifc_create", {"output_path": path, "elements": ELEMENTS})):
    output = await tools.run(isolated, tool, args)
    assert output.startswith("error:") and "IfcOpenShell is unavailable" in output, output


if __name__ == "__main__":
  with TemporaryDirectory() as workdir:
    asyncio.run(check(Path(workdir)))
  print("IFC checks passed (real IFC and tessellated geometry via tools.run and Bash)")
