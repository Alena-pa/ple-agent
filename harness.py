"""Ядро агента: цикл «подумал -> вызвал инструмент -> посмотрел результат».

Один вызов solve(session) решает одну задачу:
  1. подключает MCP-серверы задачи и собирает список инструментов;
  2. в цикле спрашивает модель, выполняет её вызовы инструментов в контейнере
     и возвращает ей результаты, пока она не ответит без инструментов;
  3. перед сдачей прогоняет самопроверку (verify.py);
  4. следит за временем: за WRAP_UP_SEC до конца просит итоговый ответ;
  5. следит за контекстом: старые длинные результаты обрезает, а когда
     разговор становится слишком длинным, заменяет старые шаги заметками.
"""

import asyncio
import json
import os
import re

import openai
import taskbridge

import mcp_tools
import prompts
import tools
import verify

MODEL = os.environ.get("MODEL_NAME", "")
# Максимальный уровень рассуждений: max у Claude/GLM, high у остальных (Gemini не принимает max).
MAX_EFFORT_MODELS = ("claude", "glm", "gpt-6", "deepseek-v4")
EFFORT = os.environ.get("REASONING_EFFORT") or (
    "max" if any(m in MODEL.lower() for m in MAX_EFFORT_MODELS) else "high"
)
MAX_OUTPUT_TOKENS = int(os.environ.get("MAX_OUTPUT_TOKENS", "32000"))
# Когда промпт длиннее этого, сжимаем контекст. Меньше контекст -> дешевле каждый шаг.
COMPACT_AT_TOKENS = int(os.environ.get("COMPACT_AT_TOKENS", "120000"))

WRAP_UP_SEC = 240  # за 4 минуты до конца просим итоговый ответ
RESULT_CHARS = 20_000  # длиннее -> обрезаем середину, полный текст сохраняем в файл
OUTPUT_DIR = os.environ.get("OUTPUT_DIR", "/tmp/agent_outputs")  # в контейнере задачи
KEEP_RECENT = 10  # столько последних результатов инструментов не трогаем при сжатии
OLD_KEEP = 400  # столько символов остаётся от старого результата
MIN_NOTES_MESSAGES = 10  # меньше сообщений -> заметки делать незачем
MAX_NUDGES = 3  # сколько раз подряд просим продолжить после пустого/обрезанного ответа
RETRY_WAITS = (5, 15, 30, 60, 120)  # паузы между повторами при ошибках API
CONTEXT_FULL = re.compile(
    r"context.?(length|window)|prompt is too long|maximum prompt length"
    r"|exceed[^.]{0,40}(token|context)",
    re.I,
)
CACHE_MARK = "claude" in MODEL.lower()

# Адрес и ключ модели берутся из OPENAI_BASE_URL и OPENAI_API_KEY (их задаёт организатор).
# Ответ на max-уровне может идти больше 15 минут, поэтому таймаут большой.
client = openai.AsyncOpenAI(max_retries=5, timeout=1800)


class Agent:

  def __init__(self, session):
    self.session = session
    self.ctx = tools.Ctx(session, reserve_sec=WRAP_UP_SEC + 30)
    self.ctx.inputs = verify.Inputs()  # исходные файлы задачи, для самопроверки
    self.mcp = mcp_tools.MCPHub(session)
    self.functions = tools.schemas()
    self.messages = []
    self.prompt_tokens = 0  # размер промпта на последнем шаге (по данным модели)
    self.saved = 0  # сколько длинных выводов сохранено в файлы
    self.reviews = 0  # сколько раз была самопроверка

  # --- основной цикл ---------------------------------------------------------

  async def solve(self):
    mcp_functions, mcp_prompt = await self.mcp.connect()
    self.functions += mcp_functions
    await self.ctx.inputs.scan(self.ctx)
    left = self.session.time_left()
    minutes = "unlimited" if left is None else int(left // 60)
    self.messages = [
        {
            "role": "system",
            "content": prompts.SYSTEM.format(
                workdir=self.session.workdir, mcp=mcp_prompt, minutes=minutes
            ),
        },
        {"role": "user", "content": self.session.instruction},
    ]
    nudges, head = 0, ""  # head: начало ответа, обрезанного по лимиту токенов
    while True:
      if self.prompt_tokens > COMPACT_AT_TOKENS:
        await self.compact()
      wrap_up = self.time_is_up()
      if wrap_up and self.messages[-1].get("content") != prompts.WRAP_UP:
        self.messages.append({"role": "user", "content": prompts.WRAP_UP})
      reply = await self.ask("none" if wrap_up else "auto")
      if reply is None:  # время вышло, пока модель думала: следующий круг — итог
        continue
      choice = reply.choices[0]
      message, cut = choice.message, choice.finish_reason == "length"
      text = head + (message.content or "")
      if text:
        self.session.final_message = text  # это уйдёт, если время кончится раньше
      # Сообщение возвращаем модели в том виде, в каком она его прислала:
      # Gemini отклоняет вызовы инструментов без своих thought signatures.
      turn = message.model_dump(exclude_none=True)

      if message.tool_calls and not wrap_up:
        nudges, head = 0, ""
        self.messages.append(turn)
        await self.run_tools(turn["tool_calls"])
        continue

      # Модель ответила без инструментов: это итог, обрезанный ответ или пустота.
      if wrap_up or nudges == MAX_NUDGES:
        return self.session.final_message
      if message.content and not cut:
        check = await verify.review(self.ctx, text, self.reviews)
        if check is None:
          return text
        self.reviews += 1
        await self.session.log(f"self-check {self.reviews}")
        self.messages += [turn, {"role": "user", "content": check}]
        continue
      nudges, head = nudges + 1, text
      if message.content:
        self.messages.append(turn)
      self.messages.append(
          {"role": "user", "content": prompts.CUT_OFF if cut else prompts.CONTINUE}
      )

  def time_is_up(self):
    left = self.session.time_left()
    return left is not None and left < WRAP_UP_SEC

  # --- вызов модели ----------------------------------------------------------

  async def ask(self, tool_choice, messages=None):
    """Один вызов модели с повторами при временных ошибках.

    Возвращает ответ или None, если наступило время сворачиваться.
    """
    waits = iter(RETRY_WAITS)
    while True:
      left = self.session.time_left()
      limit = None if left is None or tool_choice == "none" else left - WRAP_UP_SEC
      try:
        reply = await asyncio.wait_for(
            client.chat.completions.create(
                model=MODEL,
                messages=marked(messages or self.messages),
                tools=self.functions,
                tool_choice=tool_choice,
                reasoning_effort=EFFORT,
                max_completion_tokens=MAX_OUTPUT_TOKENS,
            ),
            limit if limit is None else max(limit, 1),
        )
      except asyncio.TimeoutError:
        return None
      except openai.APIError as exc:
        status = getattr(exc, "status_code", None)  # None: соединение оборвалось
        if status == 400 and CONTEXT_FULL.search(str(exc)) and messages is None:
          if await self.compact(force=True):
            continue
          raise
        wait = next(waits, None)
        retryable = status is None or status in (408, 409, 429) or status >= 500
        if wait is None or not retryable:
          raise
        if left is not None:
          wait = max(1, min(wait, left - WRAP_UP_SEC))
        await self.session.log(f"model call failed ({str(exc)[:200]}); again in {wait:.0f} s")
        await asyncio.sleep(wait)
        continue
      if reply.usage:
        details = getattr(reply.usage, "prompt_tokens_details", None)
        await self.session.usage(
            MODEL,
            reply.usage.prompt_tokens or 0,
            reply.usage.completion_tokens or 0,
            getattr(details, "cached_tokens", 0) or 0,
        )
        if messages is None:
          self.prompt_tokens = reply.usage.prompt_tokens or 0
      return reply

  # --- инструменты -----------------------------------------------------------

  async def run_tools(self, calls):
    for call in calls:
      fn = call["function"]
      await self.session.log(f"{fn['name']} {fn.get('arguments', '')[:200]}")
      try:
        args = json.loads(fn.get("arguments") or "{}")
        if not isinstance(args, dict):
          raise ValueError("not a JSON object")
        fn["arguments"] = json.dumps(args)  # строгие API требуют валидный JSON в истории
      except ValueError as exc:
        fn["arguments"] = "{}"
        result = f"error: the arguments are not a JSON object ({exc}); send the call again"
      else:
        result = await tools.run(self.ctx, fn["name"], args)
        if result is None:
          result = await self.mcp.run(fn["name"], args)
        if result is None:
          result = f"error: there is no tool named {fn['name']}"
        self.ctx.inputs.note(fn["name"], args, result, own_tool=fn["name"] in tools.REGISTRY)
        result = await self.shorten(result)
      self.messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
    left = self.session.time_left()
    if left is not None:
      self.messages[-1]["content"] += f"\n[{int(left // 60)} minutes left]"

  async def shorten(self, text):
    """Длинный результат: полный текст в файл в контейнере, модели — начало и конец."""
    if len(text) <= RESULT_CHARS:
      return text
    self.saved += 1
    path = f"{OUTPUT_DIR}/output_{self.saved}.txt"
    try:
      await self.session.write_file(path, text)
      where = f"the full text ({len(text)} characters) is in {path}"
    except taskbridge.TaskError:
      where = "the full text could not be saved"
    half = RESULT_CHARS // 2
    return f"{text[:half]}\n[... middle cut; {where} ...]\n{text[-half:]}"

  # --- управление контекстом -------------------------------------------------

  async def compact(self, force=False):
    """Сжимает разговор. Возвращает True, если что-то удалось сократить.

    Шаг 1: старые длинные результаты инструментов обрезаются до OLD_KEEP символов.
    Шаг 2: если этого мало, модель пишет заметки, и они заменяют старые шаги.
    """
    results = [m for m in self.messages if m["role"] == "tool"]
    old = results if force else results[:-KEEP_RECENT]
    cut = 0
    for m in old:
      if len(m["content"]) > 2 * OLD_KEEP:
        m["content"] = (
            m["content"][:OLD_KEEP] + "\n[... removed to save context; run the tool again if needed]"
        )
        cut += 1
    if cut:
      await self.session.log(f"context: cut {cut} old tool results")
    self.prompt_tokens = estimate_tokens(self.messages)
    if self.prompt_tokens <= COMPACT_AT_TOKENS * 0.6:
      return bool(cut)
    return await self.write_notes() or bool(cut)

  async def write_notes(self):
    split = len(self.messages) - 6
    # оставшаяся часть не может начинаться с результатов инструментов без их вызова
    while split > 2 and self.messages[split]["role"] == "tool":
      split -= 1
    if split < MIN_NOTES_MESSAGES:
      return False
    request = self.messages[:split] + [{"role": "user", "content": prompts.NOTES}]
    try:
      reply = await self.ask("none", messages=request)
    except openai.APIError as exc:
      await self.session.log(f"context: notes failed ({str(exc)[:200]})")
      return False
    notes = reply and reply.choices[0].message.content
    if not notes:
      await self.session.log("context: no notes came back, the turns are kept")
      return False
    self.messages = (
        self.messages[:2]
        + [{"role": "user", "content": prompts.NOTES_HEADER + notes}]
        + self.messages[split:]
    )
    self.prompt_tokens = estimate_tokens(self.messages)
    await self.session.log(f"context: replaced {split - 2} messages with notes")
    return True


def estimate_tokens(messages):
  """Грубая оценка с запасом: около 3 символов на токен."""
  return len(json.dumps(messages, ensure_ascii=False)) // 3


def marked(messages):
  """Для Claude помечает системный промпт и последнее сообщение для кэша промпта.

  Gemini и остальные кэшируют сами, для них ничего не меняется.
  """
  if not CACHE_MARK:
    return messages
  out = list(messages)
  for i in {0, len(out) - 1}:
    m, content = out[i], out[i].get("content")
    if isinstance(content, str) and content:
      out[i] = {
          **m,
          "content": [{"type": "text", "text": content, "cache_control": {"type": "ephemeral"}}],
      }
    else:
      out[i] = {**m, "cache_control": {"type": "ephemeral"}}
  return out


async def solve(session):
  return await Agent(session).solve()
