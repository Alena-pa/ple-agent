"""Самопроверка перед сдачей (здесь работает роль 3).

Когда модель говорит «готово», харнесс не сдаёт ответ сразу, а один раз
отправляет ей CHECKLIST вместе с проблемами, которые нашла run_checks.
Если проблемы остались, проверка повторяется: обычные проблемы не больше
MAX_REVIEWS раз, серьёзные (нет файла, ненастоящий Excel, исходные файлы не открыты) не больше
MAX_BLOCKING раз. Потом сдаём то, что есть, чтобы не зациклиться.
"""

import json
import posixpath
import re
import shlex

import taskbridge

MAX_REVIEWS = 2  # сколько раз можно вернуть модель на доработку
MAX_BLOCKING = 6  # то же, если не хватает файлов или модель не открывала исходные
MIN_TIME_SEC = 900  # если осталось меньше 15 минут, чек-лист пропускаем (файлы проверяем всегда)

CHECKLIST = """Before you finish, check your work once more:
1. Open every deliverable again: is it at the exact path, name and format the task asks for, complete and readable?
2. Re-check the key numbers with code, including units.
3. Go through the task's requirements and constraints one by one (safety, codes, limits): is each one met?
Fix anything wrong. Then reply with your final summary without calling a tool."""

PROBLEMS = "Automatic checks found these problems:\n"
BLOCKING = "The work is NOT finished: automatic checks found problems that would make it fail:\n"

# расширения файлов, которые ищем в итоговом ответе модели
EXT = r"(?:md|txt|csv|json|ya?ml|py|html|xml|docx|xlsx|pptx|pdf|ifc|dxf|dwg|zip)"
FILE_RE = re.compile(r"(?<![\w.-])((?:/|\./)?[\w./-]+\." + EXT + r")\b")
# файлы, которые задача просит создать: «create a file named `mcp.txt`», «save it to out.csv»
TASK_FILE_RE = re.compile(
    r"\b(?:create|write|save|produce|export|submit|deliver|package|bundle|zip|place|put)\b"
    r"[^.\n]{0,80}?[`'\"]?((?:/|\./)?[\w./-]+\." + EXT + r")\b",
    re.IGNORECASE,
)
# пути в задании, которые лежат в папке для результатов: output/submission.zip
OUTPUT_PATH_RE = re.compile(r"(?:^|/)(?:outputs?|deliverables|submission)/[^/]+$", re.IGNORECASE)

# где искать файлы, кроме рабочей папки
ROOTS = ("/app", "/filesystem")
# папка с таким именем лежит внутри проекта, а не является им
INNER_DIRS = re.compile(r"(?:inputs?|data|docs?|documents|files|drawings|references?|templates|src|tools|apps|outputs?)", re.I)


# Выполняется в контейнере: печатает JSON со списком [файл, ошибка] для xlsx, которые не открываются.
# Смотрит и отдельные файлы, и xlsx внутри zip. Если openpyxl нет или он сломан, хватает проверки архива.
XLSX_CHECK = r"""
import io, json, sys, zipfile
try:
  from openpyxl import load_workbook
except Exception:
  load_workbook = None

def problem(data):
  if not zipfile.is_zipfile(io.BytesIO(data)):
    return "it is not an Excel workbook (looks like plain text or another format with an .xlsx name)"
  try:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
      if "[Content_Types].xml" not in z.namelist() or z.testzip():
        return "it is a damaged or incomplete Excel workbook"
    if load_workbook:
      load_workbook(io.BytesIO(data), read_only=True).close()
  except Exception as exc:
    return f"it does not open: {type(exc).__name__}: {str(exc)[:150]}"

def excel(name):
  return name.lower().endswith((".xlsx", ".xlsm"))

bad = []
for path in sys.argv[1:]:
  try:
    if excel(path):
      with open(path, "rb") as f:
        items = [(path, f.read())]
    else:
      with zipfile.ZipFile(path) as z:
        items = [(f"{n} inside {path}", z.read(n)) for n in z.namelist() if excel(n)]
  except Exception as exc:
    bad.append([path, f"it does not open: {type(exc).__name__}"])
    continue
  bad += [[name, why] for name, data in items if (why := problem(data))]
print(json.dumps(bad))
""".strip()


# --- исходные файлы задачи -------------------------------------------------------

READ_TOOLS = ("read_file", "pdf_text", "excel_read", "cad_info", "cad_read", "ifc_info", "ifc_read")
# условие задачи: прочитать только его мало, числа лежат в остальных файлах
STATEMENTS = {"task.md", "instruction.md"}
# эти команды показывают только имена файлов или копируют их, но не читают
LISTING = {"ls", "find", "tree", "cd", "pwd", "echo", "mkdir", "stat", "file", "du", "test", "cp", "mv", "zip", "touch"}
WALK_RE = re.compile(r"\b(?:os\.walk|os\.listdir|os\.scandir|iterdir|r?glob)\b")


class Inputs:
  """Что лежало в контейнере до начала работы и открывала ли это модель."""

  def __init__(self):
    self.files = []  # полные пути исходных файлов
    self.sources = []  # то же без условия задачи
    self.project = ""  # папка проекта: обычно от неё задача считает относительные пути
    self.opened = False
    self.scripts = set()  # скрипты модели, которые читают исходные файлы

  async def scan(self, ctx):
    """Вызывается один раз, до первого шага модели."""
    self.files = [f for f in await list_files(ctx) if "/." not in f]
    self.sources = [f for f in self.files if posixpath.basename(f).lower() not in STATEMENTS]
    self.project = project_dir(ctx.session.workdir, self.files)

  def mentions(self, text):
    """Есть ли в тексте имя исходного файла, маска вроде *.pdf или обход папки."""
    names = {posixpath.basename(f) for f in self.sources}
    exts = {posixpath.splitext(n)[1] for n in names} - {""}
    return (
        any(n in text for n in names)
        or any("*" + e in text for e in exts)
        or bool(WALK_RE.search(text))
    )

  def note(self, name, args, result, own_tool=True):
    """Запоминает, что модель прочитала исходный файл. Вызывается после каждого инструмента."""
    if self.opened or not self.sources or result.startswith("error"):
      return
    if not own_tool:  # MCP: данные задачи могут приходить оттуда
      self.opened = name != "mcp_find"
    elif name in READ_TOOLS:
      self.opened = self.mentions(str(args.get("path", "")))
    elif name == "write_file":
      if self.mentions(str(args.get("content", ""))):
        self.scripts.add(posixpath.basename(str(args.get("path", ""))))
    elif name == "bash" and result.startswith("exit code 0"):
      command = str(args.get("command", ""))
      if "xargs" in command or "-exec" in command:
        self.opened = self.mentions(command)
        return
      for part in re.split(r"[|;&\n]+", command):
        words = part.split()
        if words and words[0] not in LISTING:
          if self.mentions(part) or any(s in part for s in self.scripts):
            self.opened = True


async def list_files(ctx):
  """Непустые файлы в рабочей папке и в ROOTS (не больше 3000)."""
  workdir = ctx.session.workdir.rstrip("/")  # для "/" получится "": корень целиком не обходим
  roots = [r for r in ROOTS if r != workdir and not r.startswith(workdir + "/")] if workdir else list(ROOTS)
  roots = ([workdir] if workdir else []) + roots
  command = (
      f"find {shlex.join(roots)} -maxdepth 8 \\( -name .git -o -name node_modules -o -name __pycache__ \\) -prune"
      " -o -type f -size +0 -print 2>/dev/null | head -n 3000"
  )
  try:
    result = await ctx.exec(command, 30)
  except taskbridge.TaskError:  # без списка файлов работаем дальше, просто без подсказок
    return []
  return sorted({line for line in result["output"].splitlines() if line.startswith("/")})


def project_dir(workdir, files):
  """Папка проекта: спускаемся из workdir, пока всё лежит в единственной подпапке."""
  root = workdir.rstrip("/")
  inside = [f[len(root) + 1:] for f in files if f.startswith(root + "/")]
  while inside:
    tops = {f.split("/", 1)[0] for f in inside}
    if len(tops) != 1 or any("/" not in f for f in inside):
      break
    top = tops.pop()
    if INNER_DIRS.fullmatch(top):
      break
    root += "/" + top
    inside = [f.split("/", 1)[1] for f in inside]
  return root or "/"


# --- проверки ----------------------------------------------------------------------


def wanted_files(instruction):
  """Файлы, которые задача просит создать."""
  wanted = set(TASK_FILE_RE.findall(instruction))
  wanted |= {p for p in FILE_RE.findall(instruction) if OUTPUT_PATH_RE.search(p)}
  return {clean(p) for p in wanted}


def clean(path):
  return path[2:] if path.startswith("./") else path


def where(path, files):
  """Подсказка: файл с таким именем есть, но в другом месте."""
  name = posixpath.basename(path)
  found = [f for f in files if posixpath.basename(f) == name]
  return f" (a file with this name is at {', '.join(found[:3])})" if found else ""


async def exists(ctx, path):
  return (await ctx.exec(f"test -s {shlex.quote(path)}", 30))["exit_code"] == 0


async def zip_names(ctx, files):
  """Имена файлов внутри zip-архивов, которые сделала модель."""
  made = [f for f in files if f.endswith(".zip") and f not in ctx.inputs.files][:5]
  names = set()
  for path in made:
    code = "import sys, zipfile; print(*zipfile.ZipFile(sys.argv[1]).namelist(), sep=chr(10))"
    result = await ctx.exec(shlex.join(["python3", "-c", code, path]), 30)
    if result["exit_code"] == 0:
      names |= {posixpath.basename(n) for n in result["output"].splitlines()}
  return names


async def bad_workbooks(ctx, files):
  """Excel-файлы модели (в том числе внутри zip), которые не открываются: [(файл, ошибка)]."""
  made = [f for f in files if f.lower().endswith((".xlsx", ".xlsm", ".zip")) and f not in ctx.inputs.files][:30]
  if not made:
    return []
  try:
    result = await ctx.exec(shlex.join(["python3", "-c", XLSX_CHECK, *made]), 60)
    return json.loads(result["output"].strip().splitlines()[-1]) if result["exit_code"] == 0 else []
  except (taskbridge.TaskError, ValueError, IndexError):  # проверить не вышло: сдачу не задерживаем
    return []


async def run_checks(ctx, final_text):
  """Автоматические проверки. Возвращает два списка: серьёзные проблемы и обычные.

  С серьёзными модель возвращается на доработку до MAX_BLOCKING раз.
  Сюда добавляются новые проверки: единицы, ограничения из норм, коллизии в IFC.
  """
  blocking, minor = [], []
  inputs = ctx.inputs
  files = await list_files(ctx)
  zipped = await zip_names(ctx, files)
  workdir, project = ctx.session.workdir, inputs.project

  # Проверка 1: файлы, которые задача просит создать, на месте и не пустые.
  wanted = wanted_files(ctx.session.instruction or "")
  for path in sorted(wanted)[:30]:
    if path.startswith("/"):
      if not await exists(ctx, path):
        blocking.append(f"the task asks for {path}, but it is missing or empty{where(path, files)}")
      continue
    if await exists(ctx, posixpath.join(project, path)):
      continue
    same = [f for f in files if f.endswith("/" + path)]
    if any(f.startswith(project.rstrip("/") + "/") for f in same):
      if not await exists(ctx, path):
        minor.append(f"the task asks for {path}; check that {same[0]} is the right place for it")
    elif same or await exists(ctx, path):
      at = same[0] if same else posixpath.join(workdir, path)
      blocking.append(
          f"{path} is at {at}, outside the project folder {project} that holds the task's files; unless the task"
          f" gives another full path, put it at {posixpath.join(project, path)}"
      )
    elif posixpath.basename(path) not in zipped:
      blocking.append(f"the task asks for {path}, but it is missing or empty{where(path, files)}")

  # Проверка 2: файлы, которые модель называет в ответе, существуют и не пустые.
  named = {clean(p) for p in FILE_RE.findall(final_text)} - wanted
  for path in sorted(named)[:30]:
    if any(f.endswith("/" + path) for f in files) and not path.startswith("/"):
      continue
    if posixpath.basename(path) in zipped and not path.startswith("/"):
      continue
    if not await exists(ctx, path):
      blocking.append(f"{path} is named in your summary but is missing or empty{where(path, files)}")

  # Проверка 3: файлы Excel открываются, а не просто так называются.
  for name, why in (await bad_workbooks(ctx, files))[:10]:
    blocking.append(
        f"{name}: {why}. Create it with python3 and openpyxl (Workbook, ws.append, wb.save), do not write text into"
        " an .xlsx file; if it is in a zip, build the zip again. Delete the file if it is not needed"
    )

  # Проверка 4: модель открывала исходные файлы задачи, а не только условие.
  if inputs.sources and not inputs.opened:
    some = "\n".join(f"  {f}" for f in inputs.sources[:30])
    blocking.append(
        "you have not opened any of the task's input files (the task statement does not count), so your numbers are not based on them. Read the relevant"
        f" ones and redo the work from their data:\n{some}"
    )
  return blocking, minor


async def review(ctx, final_text, done_reviews):
  """Текст для модели, если нужна ещё одна проверка, иначе None."""
  if done_reviews >= MAX_BLOCKING:
    return None
  left = ctx.session.time_left()
  short = left is not None and left < MIN_TIME_SEC  # мало времени: только быстрые проверки
  blocking, minor = await run_checks(ctx, final_text)
  if not blocking and done_reviews >= MAX_REVIEWS:
    return None
  problems = blocking + minor
  found = (BLOCKING if blocking else PROBLEMS) + "\n".join(f"- {p}" for p in problems) if problems else ""
  if done_reviews == 0 and not short:
    return CHECKLIST + ("\n\n" + found if found else "")
  return found + "\nFix them, then reply with your final summary." if found else None
