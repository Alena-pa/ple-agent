"""Read DXF files using the Python environment of the task container."""

from collections import Counter
from itertools import chain, islice
import json
import math
from pathlib import Path
import sys


MAX_VERTICES = 48
MAX_TEXT = 500
MAX_ATTRIBUTES = 12
PAGE_ENTITY_BYTES = 16_000


def open_dxf(path):
  """Use the task's ezdxf installation for both CAD operations."""
  if path.suffix.lower() == ".dwg":
    sys.exit(
        "These CAD tools read DXF only. For a DWG, look for a CAD tool offered by the task's MCP server"
        " (use mcp_find when available), or use a DXF copy if one is available."
    )
  try:
    if not path.is_file():
      sys.exit(f"DXF file not found or is not a regular file: {str(path)!r}")
  except OSError as exc:
    sys.exit(f"Cannot access DXF file {str(path)!r}: {exc}")
  if path.suffix.lower() != ".dxf":
    sys.exit("These CAD tools require a .dxf file.")

  try:
    import ezdxf
  except ImportError as exc:
    sys.exit(f"ezdxf is unavailable in this task container: {exc}")
  try:
    return ezdxf.readfile(path)
  except (ezdxf.DXFError, OSError, ValueError, IndexError) as exc:
    sys.exit(f"Cannot read DXF file {str(path)!r}; it may be damaged or unreadable: {exc}")


def drawing_info(drawing):
  from ezdxf.units import decode

  code = drawing.header.get("$INSUNITS", None)
  if code is None or code == 0:
    units = {"code": code, "status": "unspecified"}
  else:
    try:
      symbol = decode(code) if code > 0 else None
    except IndexError:
      symbol = None
    units = {"code": code, "symbol": symbol} if symbol else {"code": code, "status": "unknown"}
  return {
      "dxf_version": drawing.loaded_dxfversion or drawing.dxfversion,
      "units": units,
      "layers": sorted((item.dxf.name for item in drawing.layers), key=str.casefold),
      "layouts": drawing.layouts.names_in_taborder(),
      "modelspace_entity_counts": dict(sorted(Counter(entity.dxftype() for entity in drawing.modelspace()).items())),
  }


def note_truncation(record, field):
  fields = record.setdefault("truncated_fields", [])
  if field not in fields:
    fields.append(field)


def limit_text(value, record, field, limit=MAX_TEXT):
  if len(value) <= limit:
    return value
  note_truncation(record, field)
  return value[:limit]


def add_polyline(entity, record):
  if record["type"] == "LWPOLYLINE":
    elevation = entity.dxf.elevation
    # Iteration yields x, y, start width, end width and bulge without copying all points.
    points = (([float(x), float(y), elevation], float(bulge)) for x, y, _, _, bulge in entity)
    vertex_count = len(entity)
  else:
    record["polyline_mode"] = entity.get_mode()
    vertices = entity.vertices
    elevation = entity.dxf.elevation.z if entity.is_2d_polyline else None
    if entity.is_poly_face_mesh:
      vertices = [vertex for vertex in vertices if not vertex.is_face_record]
    points = (
        ([v.dxf.location.x, v.dxf.location.y, elevation], v.dxf.bulge)
        if elevation is not None else (list(v.dxf.location), 0.0)
        for v in vertices
    )
    vertex_count = len(vertices)
  head = list(islice(points, MAX_VERTICES))
  record.update(vertices=[point for point, _ in head], vertex_count=vertex_count, closed=entity.is_closed)
  if any(bulge for _, bulge in head):
    # Bulge at each vertex describes the outgoing segment.
    record["bulges"] = [bulge for _, bulge in head]
  if vertex_count > len(head):
    note_truncation(record, "vertices")


def add_dimension(entity, record):
  dxf = entity.dxf
  record["dimension_type"] = entity.dimtype
  # Empty text or <> denotes an automatic label. A single space suppresses the label.
  label = dxf.text
  record["label"] = limit_text(label, record, "label") if label not in ("", "<>") else None
  measurement = dxf.get("actual_measurement", None)
  source = "dxf_actual_measurement"
  if measurement is None or not math.isfinite(measurement):
    source = "calculated_from_geometry"
    try:
      measurement = entity.get_measurement()
    except (AttributeError, ArithmeticError, TypeError, ValueError):
      measurement = None
    if measurement is not None and not isinstance(measurement, (int, float)):
      # For ordinate dimensions ezdxf returns the feature displacement in WCS.
      measurement = list(measurement)
      record["measurement_coordinate_system"] = "WCS"
    elif measurement is not None:
      if not math.isfinite(measurement):
        measurement = None
      else:
        record["measurement_units"] = "degrees" if entity.dimtype in (2, 5) else "drawing_units"
  record["measurement"] = measurement
  if measurement is not None:
    record["measurement_source"] = source


def add_insert(entity, record):
  dxf = entity.dxf
  record.update(
      block_name=limit_text(dxf.name, record, "block_name"),
      insertion_point=list(dxf.insert), rotation_degrees=dxf.rotation,
      scale=[dxf.xscale, dxf.yscale, dxf.zscale],
  )
  block = entity.block()
  attached_tags = {attr.dxf.tag.casefold() for attr in entity.attribs}
  constants = (
      attr for attr in block.get_const_attdefs() if attr.dxf.tag.casefold() not in attached_tags
  ) if block is not None else ()
  attributes = list(islice(chain(entity.attribs, constants), MAX_ATTRIBUTES + 1))
  if len(attributes) > MAX_ATTRIBUTES:
    note_truncation(record, "attributes")
  record["attributes"] = [
      {"tag": limit_text(attr.dxf.tag, record, "attributes", 80),
       "text": limit_text(attr.dxf.text, record, "attributes", 160)}
      for attr in attributes[:MAX_ATTRIBUTES]
  ]


def entity_layer(entity):
  if entity.dxf.is_supported("layer"):
    return entity.dxf.layer
  # ezdxf exposes raw graphical tags for proxy or unrecognized entity types.
  return entity.graphic_properties().get("layer", "0")


def describe_entity(entity, layer):
  kind = entity.dxftype()
  dxf = entity.dxf
  record = {"type": kind, "layer": layer}
  if dxf.handle is not None:
    record["handle"] = dxf.handle

  if kind in ("TEXT", "LWPOLYLINE", "CIRCLE", "ARC", "INSERT") or (
      kind == "POLYLINE" and entity.is_2d_polyline
  ):
    record.update(coordinate_system="OCS", extrusion=list(dxf.extrusion))
  elif kind in ("LINE", "MTEXT", "POLYLINE"):
    record["coordinate_system"] = "WCS"

  if kind in ("TEXT", "MTEXT"):
    text = dxf.text if kind == "TEXT" else entity.plain_text()
    record.update(text=limit_text(text, record, "text"), insertion_point=list(dxf.insert))
  elif kind == "LINE":
    record.update(start=list(dxf.start), end=list(dxf.end))
  elif kind in ("LWPOLYLINE", "POLYLINE"):
    add_polyline(entity, record)
  elif kind in ("CIRCLE", "ARC"):
    record.update(center=list(dxf.center), radius=dxf.radius)
    if kind == "ARC":
      record.update(start_angle_degrees=dxf.start_angle, end_angle_degrees=dxf.end_angle)
  elif kind == "DIMENSION":
    add_dimension(entity, record)
  elif kind == "INSERT":
    add_insert(entity, record)
  return record


def encode_json(value):
  return json.dumps(value, separators=(",", ":"), allow_nan=False)


def drawing_page(drawing, layout, layer, entity_type, offset, limit):
  if layout is None:
    space = drawing.modelspace()
  elif layout in drawing.layouts:
    space = drawing.layouts.get(layout)
  else:
    names = ", ".join(drawing.layouts.names_in_taborder()[:12])
    sys.exit(f"Unknown layout {layout!r}. Available layouts include: {names}. See cad_info for the list.")

  layer_key = layer.casefold() if layer is not None else None
  type_key = entity_type.upper() if entity_type is not None else None
  records = []
  used_bytes = 0
  has_more = False
  skipped = 0
  # Skip based on filtered records. Keep one lookahead so a full final page has no continuation.
  for entity in space:
    if type_key is not None and entity.dxftype() != type_key:
      continue
    name = entity_layer(entity)
    if layer_key is not None and name.casefold() != layer_key:
      continue
    if skipped < offset:
      skipped += 1
      continue
    if len(records) == limit:
      has_more = True
      break
    record = describe_entity(entity, name)
    record_bytes = len(encode_json(record)) + 1
    if records and used_bytes + record_bytes > PAGE_ENTITY_BYTES:
      has_more = True
      break
    records.append(record)
    used_bytes += record_bytes

  page = {
      "layout": space.name, "offset": offset, "limit": limit, "returned": len(records),
      "has_more": has_more, "next_offset": offset + len(records) if has_more else None,
      "entities": records,
  }
  if not records:
    page["message"] = "No matching entities at this offset."
  return page


def main():
  path, operation = sys.argv[1:3]
  drawing = open_dxf(Path(path))
  try:
    result = drawing_info(drawing) if operation == "info" else drawing_page(drawing, **json.loads(sys.argv[3]))
    print(encode_json(result))
  except (AttributeError, KeyError, ValueError) as exc:
    sys.exit(f"Cannot read CAD data from {path!r}: {exc}")


if __name__ == "__main__":
  main()
