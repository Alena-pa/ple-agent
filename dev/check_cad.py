"""Exercise the CAD tools on a temporary DXF. Requires local ezdxf and Bash."""

import asyncio
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory

import ezdxf

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tools


class LocalSession:
  def __init__(self, workdir, isolated_python=False):
    self.workdir = workdir
    self.isolated_python = isolated_python

  def time_left(self):
    return None

  async def exec(self, command, timeout_sec):
    # Git Bash on Windows may not have a python3 command. Use the same interpreter as the test.
    python = shlex.quote(Path(sys.executable).as_posix())
    flags = " -I -S" if self.isolated_python else ""
    shell = os.environ.get("CAD_CHECK_BASH", "bash")
    script = self.workdir / "command.sh"
    script.write_text(f'python3() {{ {python}{flags} "$@"; }}\n{command}', encoding="utf-8", newline="\n")
    process = subprocess.run(
        [shell, script.name],
        cwd=self.workdir, capture_output=True, encoding="utf-8", timeout=timeout_sec,
    )
    return {"exit_code": process.returncode, "output": process.stdout + process.stderr}


def create_drawing(path):
  drawing = ezdxf.new("R2013", units=4)
  drawing.layers.new("Walls")
  drawing.layers.new("Notes")
  model = drawing.modelspace()
  model.add_line((1, 2, 3), (4, 5, 6), dxfattribs={"layer": "Walls"})
  model.add_lwpolyline([(1, 0, 0.5), (2, 0, 0), (2, 1, 0)], format="xyb", close=True,
                       dxfattribs={"layer": "Walls", "elevation": 3, "extrusion": (0, 1, 0)})
  model.add_polyline2d([(x, 0) for x in range(60)], dxfattribs={"layer": "Walls", "elevation": (0, 0, 2)})
  model.add_text("Wall A", dxfattribs={"layer": "Notes", "insert": (2, 4, 0)})
  model.add_mtext("First\\P" + "x" * 600, dxfattribs={"layer": "Notes", "insert": (2, 5, 0)})
  model.add_circle((4, 5, 6), 2, dxfattribs={"layer": "Walls"})
  model.add_arc((4, 5, 6), 2, 30, 60, dxfattribs={"layer": "Walls"})
  dimension = model.add_linear_dim(base=(0, 3), p1=(0, 0), p2=(12, 0), text="Span",
                                   dxfattribs={"layer": "Notes"})
  dimension.render()
  block = drawing.blocks.new("Tag")
  block.add_line((0, 0), (1, 0))
  constant = block.add_attdef("FIXED", (0, 0), text="Constant")
  constant.is_const = True
  insert = model.add_blockref("Tag", (3, 4), dxfattribs={"layer": "Notes", "rotation": 30, "xscale": 2})
  insert.add_attrib("ID", "A-12", (3, 4))
  model.add_point((1, 1), dxfattribs={"layer": "Notes"})
  drawing.layouts.new("Sheet A").add_line((0, 0), (2, 2), dxfattribs={"layer": "Walls"})
  drawing.saveas(path)


async def check(workdir):
  assert {"cad_info", "cad_read"} <= {item["function"]["name"] for item in tools.schemas()}
  path = "floor plan's copy.dxf"
  create_drawing(workdir / path)
  ctx = tools.Ctx(LocalSession(workdir), reserve_sec=0)

  async def call(name, **args):
    output = await tools.run(ctx, name, {"path": path, **args})
    assert not output.startswith("error:"), output
    try:
      return json.loads(output)
    except json.JSONDecodeError as exc:
      raise AssertionError(f"Expected a JSON response from {name}, got {output!r}") from exc

  info = await call("cad_info")
  assert info["dxf_version"] == "AC1027"
  assert info["units"] == {"code": 4, "symbol": "mm"}
  assert {"Walls", "Notes"} <= set(info["layers"])
  assert {"Model", "Sheet A"} <= set(info["layouts"])
  assert info["modelspace_entity_counts"]["LINE"] == 1
  assert info["modelspace_entity_counts"]["DIMENSION"] == 1

  for name, units in [("unitless.dxf", 0), ("unset.dxf", None)]:
    unitless = ezdxf.new()
    if units is None:
      del unitless.header["$INSUNITS"]
    else:
      unitless.units = units
    unitless.saveas(workdir / name)
    assert (await call("cad_info", path=name))["units"] == {"code": units, "status": "unspecified"}

  line = (await call("cad_read", layer="walls", entity_type="line"))["entities"]
  assert len(line) == 1 and line[0]["handle"]
  assert line[0]["start"] == [1, 2, 3] and line[0]["end"] == [4, 5, 6]
  assert line[0]["coordinate_system"] == "WCS"
  sheet = await call("cad_read", layout="Sheet A", layer="Walls", entity_type="LINE")
  assert sheet["entities"][0]["end"] == [2, 2, 0]
  assert (await call("cad_read", layer="Notes", entity_type="LINE"))["entities"] == []

  first = await call("cad_read", layer="Walls", limit=2)
  second = await call("cad_read", layer="Walls", limit=2, offset=first["next_offset"])
  third = await call("cad_read", layer="Walls", limit=2, offset=second["next_offset"])
  assert first["has_more"] and second["has_more"] and not third["has_more"]
  assert first["next_offset"] == 2 and second["next_offset"] == 4 and third["next_offset"] is None
  handles = {row["handle"] for page in (first, second, third) for row in page["entities"]}
  assert len(handles) == 5
  polyline = first["entities"][1]
  assert polyline["closed"] and polyline["vertices"][0] == [1, 0, 3]
  assert polyline["bulges"][0] == 0.5 and polyline["extrusion"] == [0, 1, 0]
  assert polyline["coordinate_system"] == "OCS"
  legacy_polyline, circle = second["entities"]
  assert legacy_polyline["vertices"][0] == [0, 0, 2]
  assert legacy_polyline["vertex_count"] == 60 and "vertices" in legacy_polyline["truncated_fields"]
  assert circle["radius"] == 2 and circle["center"] == [4, 5, 6]
  assert third["entities"][0]["start_angle_degrees"] == 30

  notes = {item["type"]: item for item in (await call("cad_read", layer="Notes"))["entities"]}
  assert notes["TEXT"]["text"] == "Wall A" and notes["TEXT"]["insertion_point"] == [2, 4, 0]
  assert notes["MTEXT"]["text"].startswith("First\nx") and "text" in notes["MTEXT"]["truncated_fields"]
  assert notes["DIMENSION"]["dimension_type"] == 0
  assert notes["DIMENSION"]["label"] == "Span" and notes["DIMENSION"]["measurement"] == 12
  assert notes["INSERT"]["block_name"] == "Tag" and notes["INSERT"]["rotation_degrees"] == 30
  assert notes["INSERT"]["insertion_point"] == [3, 4, 0] and notes["INSERT"]["scale"] == [2, 1, 1]
  assert notes["INSERT"]["attributes"] == [{"tag": "ID", "text": "A-12"}, {"tag": "FIXED", "text": "Constant"}]
  assert set(notes["POINT"]) == {"type", "layer", "handle"}

  original = (workdir / path).read_text(encoding="utf-8")
  point_tags = f"\n  0\nPOINT\n  5\n{notes['POINT']['handle']}\n"
  proxy = original.replace(point_tags, point_tags.replace("POINT", "CUSTOM_ENTITY"), 1)
  assert proxy != original
  (workdir / "proxy.dxf").write_text(proxy, encoding="utf-8")
  unknown = await call("cad_read", path="proxy.dxf", layer="Notes", entity_type="CUSTOM_ENTITY")
  assert unknown["entities"] == [{**notes["POINT"], "type": "CUSTOM_ENTITY"}], unknown

  (workdir / "bad.dxf").write_text("invalid DXF", encoding="utf-8")
  for name, kwargs, expected in (
      ("cad_info", {"path": "missing.dxf"}, "not found"),
      ("cad_info", {"path": "missing\"quote's.dxf"}, "not found"),
      ("cad_info", {"path": "bad.dxf"}, "damaged or unreadable"),
      ("cad_read", {"path": "drawing.DWG"}, "DXF only"),
      ("cad_read", {"layout": "missing"}, "Unknown layout"),
      ("cad_read", {"offset": -1}, "offset must be"),
      ("cad_read", {"limit": 0}, "limit must be"),
  ):
    output = await tools.run(ctx, name, {"path": path, **kwargs})
    assert output.startswith("error:") and expected in output, output

  isolated = tools.Ctx(LocalSession(workdir, isolated_python=True), reserve_sec=0)
  output = await tools.run(isolated, "cad_info", {"path": path})
  assert output.startswith("error:") and "ezdxf is unavailable" in output, output


if __name__ == "__main__":
  with TemporaryDirectory() as workdir:
    asyncio.run(check(Path(workdir)))
  print("CAD checks passed (real DXF via tools.run and Bash)")
