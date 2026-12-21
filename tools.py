"""Инструменты, которые модель может вызывать. Всё выполняется в контейнере задачи.

Функции регистрируются через @tool и возвращают текст для модели.
Парсеры PDF, Excel, DXF и IFC запускаются через ctx.exec и используют библиотеки задачи.
"""

import json
from pathlib import Path
import shlex

import ifc_reader
import taskbridge

# имя инструмента -> (описание для модели, функция)
REGISTRY = {}


def tool(name, description, required=None, **properties):
  """Регистрирует функцию как инструмент.

  Args:
    name: имя, под которым модель видит инструмент.
    description: что делает инструмент (по-английски, это читает модель).
    required: обязательные параметры; по умолчанию все.
    **properties: параметры в виде JSON Schema, например {"type": "string"}.
  """
  schema = {
      "type": "function",
      "function": {
          "name": name,
          "description": description,
          "parameters": {
              "type": "object",
              "properties": properties,
              "required": list(properties) if required is None else required,
          },
      },
  }

  def register(fn):
    REGISTRY[name] = (schema, fn)
    return fn

  return register


class Ctx:
  """То, что получает инструмент: сессия задачи и ограничение по времени."""

  def __init__(self, session, reserve_sec):
    self.session = session
    self.reserve_sec = reserve_sec  # это время оставляем на итоговый ответ

  def timeout(self, wanted):
    """Таймаут команды, чтобы она закончилась до того, как агент начнёт сворачиваться."""
    wanted = int(wanted or 120)
    left = self.session.time_left()
    if left is not None:
      wanted = min(wanted, int(left - self.reserve_sec))
    return max(wanted, 5)

  async def exec(self, command, timeout_sec=120):
    return await self.session.exec(command, self.timeout(timeout_sec))


# --- базовые инструменты ---------------------------------------------------


@tool(
    "bash",
    "Run a bash command in the task container and return its exit code and"
    " output (stdout and stderr together).",
    required=["command"],
    command={"type": "string"},
    timeout_sec={
        "type": "integer",
        "description": "Stop the command after this many seconds (default 120).",
    },
)
async def bash(ctx, command, timeout_sec=120):
  result = await ctx.exec(command, timeout_sec)
  note = " (timed out)" if result.get("timed_out") else ""
  return f"exit code {result['exit_code']}{note}\n{result['output']}"


@tool(
    "read_file",
    "Read a text file. Use pdf_text for PDFs, excel_read for Excel workbooks,"
    " cad_info for DXF drawings, or bash for other binary formats.",
    path={"type": "string"},
)
async def read_file(ctx, path):
  data = await ctx.session.read_file(path)
  if b"\x00" in data[:4096]:
    return (
        f"{path} is a binary file ({len(data)} bytes); open it with code"
        " instead"
    )
  return data.decode("utf-8", "replace")


@tool(
    "write_file",
    "Create or overwrite a file; parent folders are created.",
    required=["path", "content"],
    path={"type": "string"},
    content={"type": "string"},
    append={
        "type": "boolean",
        "description": "Add to the end of the file (write a large file in parts).",
    },
)
async def write_file(ctx, path, content, append=False):
  size = await ctx.session.write_file(path, content, append=bool(append))
  return f"{path} is now {size} bytes"


@tool(
    "edit_file",
    "Replace exact text in a file. old_text must occur exactly once unless"
    " replace_all is true.",
    required=["path", "old_text", "new_text"],
    path={"type": "string"},
    old_text={"type": "string"},
    new_text={"type": "string"},
    replace_all={"type": "boolean"},
)
async def edit_file(ctx, path, old_text, new_text, replace_all=False):
  text = (await ctx.session.read_file(path)).decode("utf-8")
  count = text.count(old_text)
  if count == 0:
    return f"error: old_text was not found in {path}"
  if count > 1 and not replace_all:
    return (
        f"error: old_text occurs {count} times in {path}; add context or set"
        " replace_all"
    )
  await ctx.session.write_file(path, text.replace(old_text, new_text))
  return f"replaced {count if replace_all else 1} occurrence(s) in {path}"


# --- PDF и Excel -----------------------------------------------------------


PDF_READER = r"""
from pathlib import Path
import shutil
import subprocess
import sys

path = Path(sys.argv[1]).absolute()
first, last = map(int, sys.argv[2:4])
preview = sys.argv[4] == "true"
if not path.is_file():
  sys.exit(f"PDF file not found: {path}")

if shutil.which("pdftotext"):
  result = subprocess.run(
      ["pdftotext", "-layout", "-f", str(first), "-l", str(last), "-enc", "UTF-8", str(path), "-"],
      capture_output=True, encoding="utf-8", errors="replace",
  )
  if result.returncode:
    sys.exit(f"pdftotext failed: {result.stderr.strip()}")
  pages = result.stdout.removesuffix("\f").split("\f")
  if not preview and len(pages) < last - first + 1:
    sys.exit(f"Page {last} is out of range; the PDF ends at page {first + len(pages) - 1}.")
  backend = "pdftotext"
else:
  try:
    import pymupdf
  except ImportError:
    try:
      from pypdf import PdfReader
    except ImportError:
      sys.exit("No PDF text extractor is available in this task container (pdftotext, PyMuPDF, pypdf).")
    backend = "pypdf"
    with path.open("rb") as source:
      pdf = PdfReader(source)
      page_count = len(pdf.pages)
      if not preview and last > page_count:
        sys.exit(f"Page {last} is out of range; the PDF has {page_count} pages.")
      pages = [pdf.pages[index].extract_text() for index in range(first - 1, min(last, page_count))]
  else:
    backend = "PyMuPDF"
    with pymupdf.open(path) as pdf:
      page_count = pdf.page_count
      if not preview and last > page_count:
        sys.exit(f"Page {last} is out of range; the PDF has {page_count} pages.")
      pages = [pdf[index].get_text(sort=True) for index in range(first - 1, min(last, page_count))]

print(f"{path.name} | {backend}")
for number, page in enumerate(pages, start=first):
  text = (page or "").rstrip()
  print(f"\n--- Page {number} ---")
  print(text or "[No extractable text on this page. It may be blank or require OCR.]")
""".strip()


EXCEL_READER = r"""
import json
from pathlib import Path
import sys

path = Path(sys.argv[1]).absolute()
sheet, address = sys.argv[2:4]
data_only = sys.argv[4] == "true"
if not path.is_file():
  sys.exit(f"Workbook not found: {path}")
if path.suffix.lower() not in (".xlsx", ".xlsm"):
  sys.exit("excel_read supports .xlsx and .xlsm workbooks.")

try:
  from openpyxl import load_workbook
  from openpyxl.utils.cell import range_boundaries
except ImportError as exc:
  sys.exit(f"openpyxl is unavailable in this task container: {exc}")

workbook = load_workbook(path, read_only=True, data_only=data_only)
try:
  if not sheet:
    result = {"sheets": workbook.sheetnames}
  else:
    if sheet not in workbook.sheetnames:
      sys.exit(f"Unknown worksheet {sheet!r}. Available sheets: {', '.join(workbook.sheetnames)}")
    try:
      left, top, right, bottom = range_boundaries(address)
    except ValueError:
      sys.exit(f"Invalid Excel range {address!r}. Use a cell or bounded A1 range such as B2:F15.")
    if None in (left, top, right, bottom) or not (
        1 <= left <= right <= 16384 and 1 <= top <= bottom <= 1048576
    ):
      sys.exit(f"Invalid Excel range {address!r}. Use a bounded A1 range within the worksheet.")
    width = right - left + 1
    height = bottom - top + 1
    if width * height > 1000:
      sys.exit("The requested range exceeds 1000 cells. Read a smaller range.")

    worksheet = workbook[sheet]
    if not hasattr(worksheet, "iter_rows"):
      sys.exit(f"Sheet {sheet!r} is a chart sheet and has no cells.")
    rows = list(worksheet.iter_rows(
        min_row=top, max_row=bottom, min_col=left, max_col=right, values_only=True,
    ))
    rows.extend([[None] * width for _ in range(height - len(rows))])
    result = {"sheet": sheet, "range": address, "data_only": data_only, "rows": rows}
finally:
  workbook.close()

print(json.dumps(result, ensure_ascii=False, default=str))
""".strip()


async def run_reader(ctx, script, *args):
  command = shlex.join(["python3", "-", *args])
  result = await ctx.exec(
      'command -v python3 >/dev/null || { echo "python3 is unavailable in this task container"; exit 127; }\n'
      f"PYTHONIOENCODING=utf-8 {command} <<'PLE_READER_PY'\n{script}\nPLE_READER_PY\n"
  )
  if result.get("timed_out"):
    return "error: file reading timed out; try a smaller selection"
  if result["exit_code"] != 0:
    return f"error: {result['output'].strip()}"
  if result.get("truncated"):
    return "error: the result exceeded the task container output limit; request a smaller range"
  return result["output"]


@tool(
    "pdf_text",
    "Extract text from a PDF by page (1-based, inclusive, up to 10 pages)."
    " With neither page argument, reads up to the first three pages."
    " Returns page labels and flags pages without extractable text.",
    required=["path"],
    path={"type": "string"},
    start_page={"type": "integer", "minimum": 1, "description": "First page. Use alone to read a single page."},
    end_page={"type": "integer", "minimum": 1, "description": "Last page, inclusive. Use alone to start at page 1."},
)
async def pdf_text(ctx, path, start_page=None, end_page=None):
  preview = start_page is None and end_page is None
  if start_page is None:
    start_page = 1
  if end_page is None:
    end_page = 3 if preview else start_page
  if not (1 <= start_page <= end_page and end_page - start_page < 10):
    return "error: specify an inclusive range of up to 10 pages, starting at page 1 or later"
  return await run_reader(ctx, PDF_READER, path, str(start_page), str(end_page), "true" if preview else "false")


@tool(
    "excel_read",
    "List sheets in an XLSX/XLSM workbook (omit sheet), or read a sheet's cells"
    " as JSON rows. Use a bounded A1 range of up to 1000 cells.",
    required=["path"],
    path={"type": "string"},
    sheet={"type": "string", "description": "Exact worksheet name. Omit to list sheets."},
    cell_range={"type": "string", "description": "A cell or range like B2:F15. Defaults to A1:J20."},
    data_only={
        "type": "boolean",
        "description": "True returns saved formula results (null if unavailable). False returns formulas.",
    },
)
async def excel_read(ctx, path, sheet="", cell_range=None, data_only=False):
  if not sheet and cell_range is not None:
    return "error: specify the sheet when requesting a cell range, or omit both to list sheets"
  address = "A1:J20" if cell_range is None else cell_range.strip()
  return await run_reader(ctx, EXCEL_READER, path, sheet, address, "true" if data_only else "false")


# --- CAD -------------------------------------------------------------------


CAD_READER = Path(__file__).with_name("cad_reader.py").read_text(encoding="utf-8")


@tool(
    "cad_info",
    "Inspect a DXF drawing. Returns its version, header units, layers, layout names"
    " and entity counts by type in model space. Use cad_read for entity geometry.",
    path={"type": "string", "description": "Path to a DXF file in the task container."},
)
async def cad_info(ctx, path):
  return await run_reader(ctx, CAD_READER, path, "info")


@tool(
    "cad_read",
    "Read a page of entities from a DXF layout, optionally filtered by layer and type."
    " Use next_offset when has_more is true. Geometry uses the declared coordinate system."
    " For OCS geometry, extrusion is the local Z direction in WCS. INSERTs include"
    " attributes without expanding block geometry.",
    required=["path"],
    path={"type": "string", "description": "Path to a DXF file in the task container."},
    layout={"type": "string", "description": "Layout name from cad_info. Defaults to model space."},
    layer={"type": "string", "description": "Optional exact layer name, case-insensitive."},
    entity_type={"type": "string", "description": "Optional DXF type, such as LINE or MTEXT, case-insensitive."},
    offset={"type": "integer", "minimum": 0, "description": "Number of matching entities to skip. Defaults to 0."},
    limit={"type": "integer", "minimum": 1, "maximum": 100, "description": "Maximum matches per page, 1–100. Defaults to 25."},
)
async def cad_read(ctx, path, layout=None, layer=None, entity_type=None, offset=0, limit=25):
  if type(offset) is not int or offset < 0:
    return "error: offset must be a non-negative integer"
  if type(limit) is not int or not 1 <= limit <= 100:
    return "error: limit must be an integer between 1 and 100"
  filters = {"layout": layout, "layer": layer, "entity_type": entity_type}
  for name, value in filters.items():
    if value is not None and (not isinstance(value, str) or not value.strip()):
      return f"error: {name} must be a non-empty string when supplied"
  return await run_reader(ctx, CAD_READER, path, "read", json.dumps({**filters, "offset": offset, "limit": limit}))


# --- IFC -------------------------------------------------------------------


IFC_READER = Path(ifc_reader.__file__).read_text(encoding="utf-8")
IFC_ENTRY = f"{IFC_READER}\nmain()"


@tool(
    "ifc_info",
    "Inspect an IFC model: schema, declared length unit, storeys with stored elevations,"
    " and physical element counts by IFC class.",
    path={"type": "string", "description": "Path to an .ifc file in the task container."},
)
async def ifc_info(ctx, path):
  return await run_reader(ctx, IFC_ENTRY, path, "info")


@tool(
    "ifc_read",
    "Read a page of IFC elements with GlobalIds, names, spatial containers, placements"
    " and property sets. Use next_offset when has_more is true. Positions are object"
    " placement origins in model coordinates and the file's declared length unit.",
    required=["path"],
    path={"type": "string", "description": "Path to an .ifc file in the task container."},
    entity_type={"type": "string", "description": "Optional IFC element class, including subtypes. Defaults to physical elements."},
    global_id={"type": "string", "description": "Optional exact, case-sensitive GlobalId to look up."},
    offset={"type": "integer", "minimum": 0, "description": "Number of matching elements to skip. Defaults to 0."},
    limit={"type": "integer", "minimum": 1, "maximum": 100, "description": "Maximum matches per page, 1–100. Defaults to 25."},
)
async def ifc_read(ctx, path, entity_type=None, global_id=None, offset=0, limit=25):
  if type(offset) is not int or offset < 0:
    return "error: offset must be a non-negative integer"
  if type(limit) is not int or not 1 <= limit <= 100:
    return "error: limit must be an integer between 1 and 100"
  filters = {"entity_type": entity_type, "global_id": global_id}
  for name, value in filters.items():
    if value is not None and (not isinstance(value, str) or not value.strip()):
      return f"error: {name} must be a non-empty string when supplied"
  return await run_reader(ctx, IFC_ENTRY, path, "read", json.dumps({**filters, "offset": offset, "limit": limit}))


@tool(
    "ifc_create",
    "Create or replace an IFC4 file in metres with one project, site, building and storey."
    " Creates axis-aligned rectangular solids contained in that storey. Supported classes: "
    + ", ".join(ifc_reader.SUPPORTED_CLASSES) + ".",
    output_path={"type": "string", "description": "Destination .ifc path in the task container."},
    elements={
        "type": "array",
        "description": "Rectangular solids. Coordinates are lower corners in the storey coordinate system.",
        "items": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Element name."},
                "entity_type": {"type": "string", "enum": list(ifc_reader.SUPPORTED_CLASSES)},
                "x": {"type": "number", "description": "Lower corner X in metres."},
                "y": {"type": "number", "description": "Lower corner Y in metres."},
                "z": {"type": "number", "description": "Lower corner Z in metres."},
                "length": {"type": "number", "description": "Positive extent along X in metres."},
                "width": {"type": "number", "description": "Positive extent along Y in metres."},
                "height": {"type": "number", "description": "Positive extent along Z in metres."},
            },
            "required": ["name", "entity_type", "x", "y", "z", "length", "width", "height"],
        },
    },
)
async def ifc_create(ctx, output_path, elements):
  try:
    payload = json.dumps(elements, allow_nan=False)
  except (TypeError, ValueError):
    return "error: elements must be JSON data with finite numbers (no NaN or infinity)"
  # A Python string literal in the quoted heredoc avoids the per-argument size limit.
  return await run_reader(ctx, f"{IFC_READER}\nmain({payload!r})", output_path, "create")


# --- вызов ------------------------------------------------------------------


def schemas():
  return [schema for schema, _ in REGISTRY.values()]


async def run(ctx, name, args):
  """Вызывает инструмент `name`. Любая ошибка возвращается модели текстом."""
  if name not in REGISTRY:
    return None  # не наш инструмент: может быть, это MCP
  _, fn = REGISTRY[name]
  try:
    return str(await fn(ctx, **args))
  except taskbridge.Cancelled:
    raise
  except TypeError as exc:  # модель прислала не те параметры
    return f"error: wrong arguments for {name}: {exc}"
  except Exception as exc:  # pylint: disable=broad-except
    return f"error: {type(exc).__name__}: {exc}"

