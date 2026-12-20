"""Инструменты задачи из её MCP-серверов (документы, таблицы, почта, CAD).

Если инструментов немного, модель видит их напрямую как обычные функции
(`<server>__<tool>`). Если их сотни, в промпт попадают только имена, а модель
получает два инструмента: mcp_find (показать параметры) и mcp_call (вызвать).
"""

import json
import re

import taskbridge

import prompts

DIRECT_MCP_CHARS = 40_000  # описания всех инструментов меньше этого -> отдаём напрямую
MAX_DIRECT_TOOLS = 100

FIND_CALL = [
    {
        "type": "function",
        "function": {
            "name": "mcp_find",
            "description": (
                "Show the description and parameters of the task's own tools"
                " that match a query."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "A tool name, or words for what you need.",
                    }
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "mcp_call",
            "description": "Run one of the task's own tools.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tool": {"type": "string", "description": "Its name as listed."},
                    "arguments": {"type": "object"},
                },
                "required": ["tool", "arguments"],
            },
        },
    },
]


class MCPHub:
  """Все MCP-серверы задачи в одном месте."""

  def __init__(self, session):
    self.session = session
    self.tools = {}  # имя для модели -> (клиент, описание инструмента)
    self.direct = False

  async def connect(self):
    """Подключается к серверам. Возвращает (функции для модели, кусок промпта)."""
    for spec in self.session.mcp_servers:
      name = str(spec.get("name") or "mcp")
      client = taskbridge.MCPClient(self.session, spec["url"], client="ple-agent")
      try:
        await client.initialize()
        found = await client.list_tools()
      except (taskbridge.TaskError, taskbridge.MCPError, KeyError, ValueError) as exc:
        await self.session.log(f"MCP server {name} unavailable: {exc}")
        continue
      for t in found:
        key = re.sub(r"[^A-Za-z0-9_-]", "_", f"{name}__{t['name']}")[:64]
        while key in self.tools:
          key += "_"
        self.tools[key] = (client, t)
      await self.session.log(f"MCP server {name}: {len(found)} tools")
    if not self.tools:
      return [], ""
    functions = [
        {
            "type": "function",
            "function": {
                "name": key,
                "description": (t["description"] or t["name"])[:1024],
                "parameters": {
                    k: v for k, v in t["inputSchema"].items() if k != "$schema"
                }
                or {"type": "object", "properties": {}},
            },
        }
        for key, (_, t) in self.tools.items()
    ]
    if (
        len(json.dumps(functions)) <= DIRECT_MCP_CHARS
        and len(functions) <= MAX_DIRECT_TOOLS
    ):
      self.direct = True
      return functions, prompts.MCP_DIRECT
    servers = {}
    for key in self.tools:
      servers.setdefault(key.split("__")[0], []).append(key)
    catalog = "\n".join(f"{s}: {', '.join(keys)}" for s, keys in servers.items())
    return FIND_CALL, prompts.MCP_CATALOG.format(catalog=catalog)

  async def run(self, name, args):
    """Вызов MCP-инструмента. None, если это имя не относится к MCP."""
    if name == "mcp_find" and not self.direct:
      return self.find(str(args.get("query", "")))
    if name == "mcp_call" and not self.direct:
      name, args = str(args.get("tool", "")), args.get("arguments") or {}
      if name not in self.tools:
        return f"error: no tool named {name!r}; use mcp_find"
    elif name not in self.tools:
      return None
    client, t = self.tools[name]
    try:
      result = await client.call_tool(t["name"], args)
    except taskbridge.Cancelled:
      raise
    except (taskbridge.TaskError, taskbridge.MCPError) as exc:
      return f"error: {exc}"
    return as_text(result)

  def find(self, query):
    words = [w for w in re.split(r"[^a-z0-9]+", query.lower()) if w]

    def score(item):
      key, (_, t) = item
      text = f"{key} {t['description']}".lower()
      return (
          100 * (key == query)
          + 3 * sum(w in key.lower() for w in words)
          + sum(w in text for w in words)
      )

    best = [i for i in sorted(self.tools.items(), key=score, reverse=True)[:8] if score(i) > 0]
    if not best:
      return f"no tool matches {query!r}; the names are listed in the system prompt"
    return "\n\n".join(
        f"{key}: {t['description']}\nparameters: {json.dumps(t['inputSchema'])}"
        for key, (_, t) in best
    )


def as_text(result):
  """Ответ MCP-инструмента -> текст для модели."""
  parts = []
  for item in result.get("content") or []:
    kind = item.get("type") if isinstance(item, dict) else None
    if kind == "text":
      parts.append(str(item.get("text", "")))
    elif kind in ("resource", "resource_link"):
      parts.append(json.dumps(item))
    else:
      parts.append(f"[{kind or 'unknown'} content not shown]")
  if not parts and result.get("structuredContent") is not None:
    parts.append(json.dumps(result["structuredContent"]))
  text = "\n".join(parts) or "(no content)"
  return f"error: {text}" if result.get("isError") else text
