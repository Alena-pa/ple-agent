"""Read and create IFC models using IfcOpenShell in the task container."""

from collections import Counter
from itertools import islice
import json
import math
from pathlib import Path
import sys
from tempfile import TemporaryDirectory


SUPPORTED_CLASSES = ("IfcBuildingElementProxy", "IfcWall", "IfcSlab", "IfcBeam", "IfcColumn")
POSITION_FIELDS = ("x", "y", "z")
SIZE_FIELDS = ("length", "width", "height")
PAGE_ENTITY_BYTES = 16_000
PROPERTY_BYTES = 4_000


def open_ifc(library, path):
  if not path.is_file():
    raise ValueError(f"IFC file not found or is not a regular file: {str(path)!r}")
  try:
    return library.open(str(path))
  except (library.Error, OSError, RuntimeError, ValueError) as exc:
    detail = str(exc)
  raise ValueError(f"Cannot open IFC file {str(path)!r}; it may be damaged or unreadable: {detail}")


def length_unit(model):
  declared = {
      unit.id(): unit
      for project in model.by_type("IfcProject") if project.UnitsInContext is not None
      for unit in project.UnitsInContext.Units
      if getattr(unit, "UnitType", None) == "LENGTHUNIT"
  }
  if not declared:
    return {"status": "unspecified"}
  if len(declared) > 1:
    return {"status": "ambiguous"}
  unit = next(iter(declared.values()))
  return {"status": "declared", "ifc_class": unit.is_a(), "name": unit.Name,
          "prefix": getattr(unit, "Prefix", None)}


def is_physical(element):
  return not (element.is_a("IfcFeatureElementSubtraction") or element.is_a("IfcVirtualElement"))


def model_info(model):
  storeys = []
  for storey in model.by_type("IfcBuildingStorey"):
    elevation = storey.Elevation
    storeys.append({
        "ifc_class": storey.is_a(), "global_id": storey.GlobalId, "name": storey.Name,
        "elevation": elevation,
        "elevation_status": "unspecified" if elevation is None else "stored in IfcBuildingStorey.Elevation",
    })
  counts = Counter(element.is_a() for element in model.by_type("IfcElement") if is_physical(element))
  return {"schema": model.schema, "length_unit": length_unit(model), "storeys": storeys,
          "element_counts": dict(sorted(counts.items()))}


def placement_record(element, unit):
  from ifcopenshell.util.placement import get_local_placement

  placement = element.ObjectPlacement
  if placement is None:
    return {"status": "unspecified", "length_unit": unit}

  # Resolve the full local placement chain. Do not silently drop unsupported parents.
  parent = placement
  visited = set()
  while parent is not None:
    if not parent.is_a("IfcLocalPlacement"):
      return {"status": "unavailable", "reason": f"Unsupported placement: {parent.is_a()}", "length_unit": unit}
    if parent.id() in visited:
      return {"status": "unavailable", "reason": "Cyclic placement chain", "length_unit": unit}
    visited.add(parent.id())
    parent = parent.PlacementRelTo
  try:
    coordinates = [float(value) for value in get_local_placement(placement)[:3, 3]]
    if all(math.isfinite(value) for value in coordinates):
      return {"coordinates": coordinates, "coordinate_system": "model placement coordinates (root of ObjectPlacement chain)",
              "length_unit": unit}
  except (ArithmeticError, AttributeError, RuntimeError, TypeError, ValueError):
    pass
  return {"status": "unavailable", "reason": "Invalid local placement", "length_unit": unit}


def mark_truncated(record, field):
  fields = record.setdefault("truncated_fields", [])
  if field not in fields:
    fields.append(field)


def short_text(value, record, field, limit=280):
  if value is not None and len(value) > limit:
    mark_truncated(record, field)
    return value[:limit]
  return value


def encode_json(value):
  return json.dumps(value, separators=(",", ":"), allow_nan=False)


def compact_property(value, record, depth=0):
  field = "property_sets"
  if isinstance(value, str):
    return short_text(value, record, field)
  if isinstance(value, (tuple, list, dict)):
    if depth >= 3:
      mark_truncated(record, field)
      return None
    if len(value) > 12:
      mark_truncated(record, field)
    if isinstance(value, dict):
      return {key: compact_property(item, record, depth + 1) for key, item in islice(value.items(), 12)}
    return [compact_property(item, record, depth + 1) for item in value[:12]]
  if isinstance(value, float) and not math.isfinite(value):
    mark_truncated(record, field)
    return None
  if hasattr(value, "is_a"):
    return {"ifc_class": value.is_a(), "step_id": value.id()}
  return value


def compact_property_sets(element, record):
  from ifcopenshell.util.element import get_psets

  result = {}
  used = 0
  for set_name, properties in get_psets(element, psets_only=True).items():
    used += len(encode_json(set_name)) + 4
    if used > PROPERTY_BYTES:
      mark_truncated(record, "property_sets")
      break
    result[set_name] = preview = {}
    for name, value in properties.items():
      if name == "id":  # IfcOpenShell's internal STEP id, not an IFC property.
        continue
      compact = compact_property(value, record)
      size = len(encode_json([name, compact]))
      if used + size > PROPERTY_BYTES:
        mark_truncated(record, "property_sets")
        continue
      preview[name] = compact
      used += size
  return result


def describe_element(element, unit):
  from ifcopenshell.util.element import get_container

  record = {"ifc_class": element.is_a(), "global_id": element.GlobalId}
  record["name"] = short_text(element.Name, record, "name")
  container = get_container(element)
  record["container"] = None if container is None else {
      "ifc_class": container.is_a(), "global_id": container.GlobalId,
      "name": short_text(container.Name, record, "container.name"),
  }
  record["position"] = placement_record(element, unit)
  record["property_sets"] = compact_property_sets(element, record)
  return record


def select_elements(model, entity_type, global_id):
  if entity_type is not None:
    from ifcopenshell.ifcopenshell_wrapper import schema_by_name
    from ifcopenshell.util.schema import is_a

    try:
      declaration = schema_by_name(model.schema_identifier).declaration_by_name(entity_type).as_entity()
    except RuntimeError as exc:
      raise ValueError(f"Unknown IFC class {entity_type!r} in {model.schema}.") from exc
    if declaration is None or not is_a(declaration, "IfcElement"):
      raise ValueError(f"{entity_type!r} is not an IFC element class.")
    entity_type = declaration.name()

  if global_id is not None:
    try:
      element = model.by_guid(global_id)
    except RuntimeError as exc:
      raise ValueError(f"GlobalId {global_id!r} not found.") from exc
    if element is None:
      raise ValueError(f"GlobalId {global_id!r} not found.")
    if not element.is_a("IfcElement"):
      raise ValueError(f"GlobalId {global_id!r} belongs to {element.is_a()}, not an IFC element.")
    return [element] if entity_type is None or element.is_a(entity_type) else []

  entities = model.by_type(entity_type or "IfcElement")
  return entities if entity_type is not None else (element for element in entities if is_physical(element))


def model_page(model, entity_type, global_id, offset, limit):
  unit = length_unit(model)
  records = []
  used = 0
  has_more = False
  for index, element in enumerate(select_elements(model, entity_type, global_id)):
    if index < offset:
      continue
    if len(records) == limit:
      has_more = True
      break
    record = describe_element(element, unit)
    size = len(encode_json(record)) + 1
    if records and used + size > PAGE_ENTITY_BYTES:
      has_more = True
      break
    records.append(record)
    used += size

  page = {"length_unit": unit, "offset": offset, "limit": limit, "returned": len(records),
          "has_more": has_more, "next_offset": offset + len(records) if has_more else None,
          "elements": records}
  if not records:
    page["message"] = "No matching elements at this offset."
  return page


def validated_elements(elements):
  if not isinstance(elements, list):
    raise ValueError("elements must be a list of element objects.")
  validated = []
  for index, element in enumerate(elements, start=1):
    if not isinstance(element, dict):
      raise ValueError(f"Element {index} must be an object.")
    name = element.get("name")
    kind = element.get("entity_type")
    if not isinstance(name, str) or not name.strip() or len(name) > 255:
      raise ValueError(f"Element {index}: name must be a non-empty string of up to 255 characters.")
    if kind not in SUPPORTED_CLASSES:
      raise ValueError(f"Element {index}: unsupported IFC class {kind!r}. Allowed: {', '.join(SUPPORTED_CLASSES)}.")
    numbers = {}
    for field in POSITION_FIELDS + SIZE_FIELDS:
      value = element.get(field)
      try:
        finite = type(value) in (int, float) and math.isfinite(value)
      except OverflowError:
        finite = False
      if not finite:
        raise ValueError(f"Element {index}: {field} must be a finite number.")
      if field in SIZE_FIELDS and value <= 0:
        raise ValueError(f"Element {index}: {field} must be positive.")
      numbers[field] = float(value)
    position = tuple(numbers[field] for field in POSITION_FIELDS)
    dimensions = tuple(numbers[field] for field in SIZE_FIELDS)
    for coordinate, size in zip(position, dimensions):
      if not math.isfinite(coordinate + size) or coordinate + size == coordinate or size / 2 == 0:
        raise ValueError(f"Element {index}: its extent cannot be represented at the specified position.")
    validated.append((name, kind, position, dimensions))
  return validated


def axis3(model, coordinates):
  return model.create_entity("IfcAxis2Placement3D", Location=model.create_entity("IfcCartesianPoint", Coordinates=coordinates))


def local_placement(model, coordinates, parent=None):
  return model.create_entity("IfcLocalPlacement", PlacementRelTo=parent, RelativePlacement=axis3(model, coordinates))


def create_model(library, elements):
  from ifcopenshell.guid import new

  model = library.file(schema="IFC4")
  origin = (0.0, 0.0, 0.0)
  context = model.create_entity("IfcGeometricRepresentationContext", ContextType="Model",
                                CoordinateSpaceDimension=3, Precision=1e-8, WorldCoordinateSystem=axis3(model, origin))
  body = model.create_entity("IfcGeometricRepresentationSubContext", ContextIdentifier="Body", ContextType="Model",
                             ParentContext=context, TargetView="MODEL_VIEW")
  metre = model.create_entity("IfcSIUnit", UnitType="LENGTHUNIT", Name="METRE")
  units = model.create_entity("IfcUnitAssignment", Units=[metre])
  project = model.create_entity("IfcProject", GlobalId=new(), Name="Project", UnitsInContext=units,
                                RepresentationContexts=[context])
  parent = project
  parent_placement = None
  for kind, name in (("IfcSite", "Site"), ("IfcBuilding", "Building"), ("IfcBuildingStorey", "Storey")):
    placement = local_placement(model, origin, parent_placement)
    spatial = model.create_entity(kind, GlobalId=new(), Name=name, CompositionType="ELEMENT", ObjectPlacement=placement)
    model.create_entity("IfcRelAggregates", GlobalId=new(), RelatingObject=parent, RelatedObjects=[spatial])
    parent, parent_placement = spatial, placement
  storey = parent
  storey.Elevation = 0.0
  up = model.create_entity("IfcDirection", DirectionRatios=(0.0, 0.0, 1.0))

  products = []
  for name, kind, position, (length, width, height) in elements:
    # Rectangle profiles are centred on their origin. Shift the profile so the product origin is the lower corner.
    center = model.create_entity("IfcCartesianPoint", Coordinates=(length / 2, width / 2))
    profile_position = model.create_entity("IfcAxis2Placement2D", Location=center)
    profile = model.create_entity("IfcRectangleProfileDef", ProfileType="AREA", Position=profile_position,
                                  XDim=length, YDim=width)
    solid = model.create_entity("IfcExtrudedAreaSolid", SweptArea=profile, Position=axis3(model, origin),
                                ExtrudedDirection=up, Depth=height)
    shape = model.create_entity("IfcShapeRepresentation", ContextOfItems=body, RepresentationIdentifier="Body",
                                RepresentationType="SweptSolid", Items=[solid])
    representation = model.create_entity("IfcProductDefinitionShape", Representations=[shape])
    products.append(model.create_entity(kind, GlobalId=new(), Name=name, PredefinedType="NOTDEFINED",
                                        ObjectPlacement=local_placement(model, position, parent_placement),
                                        Representation=representation))
  if products:
    model.create_entity("IfcRelContainedInSpatialStructure", GlobalId=new(), RelatingStructure=storey,
                        RelatedElements=products)
  return model


def write_model(library, path, elements):
  model = create_model(library, validated_elements(elements))
  path.parent.mkdir(parents=True, exist_ok=True)
  # Reopen the written model before publishing it, so failed writes leave an existing destination intact.
  with TemporaryDirectory(dir=path.parent) as temp:
    candidate = Path(temp) / "model.ifc"
    model.write(str(candidate))
    reopened = open_ifc(library, candidate)
    count = len(reopened.by_type("IfcElement"))
    if reopened.schema != "IFC4" or count != len(elements):
      raise ValueError("Written model did not reopen with the expected schema and element count.")
    candidate.replace(path)
  return {"path": str(path), "schema": reopened.schema, "element_count": count}


def main(elements_json=None):
  raw_path, operation = sys.argv[1:3]
  path = Path(raw_path)
  if path.suffix.lower() != ".ifc":
    sys.exit("Expected a path ending in .ifc.")
  try:
    import ifcopenshell
  except (ImportError, OSError) as exc:
    sys.exit(f"IfcOpenShell is unavailable in this task container: {exc}")
  try:
    if operation == "create":
      result = write_model(ifcopenshell, path, json.loads(elements_json))
    else:
      model = open_ifc(ifcopenshell, path)
      result = model_info(model) if operation == "info" else model_page(model, **json.loads(sys.argv[3]))
    print(encode_json(result))
  except (ifcopenshell.Error, AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
    sys.exit(f"IFC {operation} failed for {raw_path!r}: {exc}")
