"""Самопроверка перед сдачей (здесь работает роль 3).

Когда модель говорит «готово», харнесс не сдаёт ответ сразу, а один раз
отправляет ей CHECKLIST вместе с проблемами, которые нашла run_checks.
Если проблемы остались, проверка повторяется (не больше MAX_REVIEWS раз).
"""

import re
import shlex

MAX_REVIEWS = 2  # сколько раз можно вернуть модель на доработку
MIN_TIME_SEC = 900  # если осталось меньше 15 минут, проверку пропускаем

CHECKLIST = """Before you finish, check your work once more:
1. Open every deliverable again: is it at the exact path, name and format the task asks for, complete and readable?
2. Re-check the key numbers with code, including units.
3. Go through the task's requirements and constraints one by one (safety, codes, limits): is each one met?
Fix anything wrong. Then reply with your final summary without calling a tool."""

PROBLEMS = "Automatic checks found these problems:\n"

# расширения файлов, которые ищем в итоговом ответе модели
FILE_RE = re.compile(
    r"(?<![\w.-])((?:/|\./)?[\w./-]+\.(?:md|txt|csv|json|ya?ml|py|html|xml|docx|xlsx|pptx|pdf|ifc|dxf|dwg))\b"
)


async def run_checks(ctx, final_text):
  """Автоматические проверки. Возвращает список проблем (пустой, если всё хорошо).

  Сюда добавляются новые проверки: единицы, ограничения из норм, коллизии в IFC.
  """
  problems = []
  # Проверка 1: файлы, которые модель называет в ответе, существуют и не пустые.
  for path in sorted(set(FILE_RE.findall(final_text)))[:30]:
    result = await ctx.exec(f"test -s {shlex.quote(path)}", 30)
    if result["exit_code"] != 0:
      problems.append(f"{path} is named in your summary but is missing or empty")
  return problems


async def review(ctx, final_text, done_reviews):
  """Текст для модели, если нужна ещё одна проверка, иначе None."""
  left = ctx.session.time_left()
  if done_reviews >= MAX_REVIEWS or (left is not None and left < MIN_TIME_SEC):
    return None
  problems = await run_checks(ctx, final_text)
  found = PROBLEMS + "\n".join(f"- {p}" for p in problems) if problems else ""
  if done_reviews == 0:
    return CHECKLIST + ("\n\n" + found if found else "")
  return found + "\nFix them, then reply with your final summary." if found else None
