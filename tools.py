"""Инструменты, которые модель может вызывать. Всё выполняется в контейнере задачи.

Как добавить свой инструмент (роль 2):

    @tool("pdf_text", "Extract the text of a PDF file.", path={"type": "string"})
    async def pdf_text(ctx, path):
        result = await ctx.exec(f"pdftotext {shlex.quote(path)} -")
        return result["output"]

Функция получает `ctx` (доступ к контейнеру) и аргументы, которые прислала модель,
и возвращает текст. Длинный текст харнесс сам обрежет и сохранит целиком в файл.
Ошибку можно просто выбросить исключением: модель увидит её текст и попробует иначе.
"""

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
    "Read a text file. For PDF, Excel, Word, CAD and other binary formats use"
    " bash with python3 or the tools installed in the container.",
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

