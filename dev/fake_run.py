"""Проверка харнесса без Docker и без настоящей модели.

Запускает serve.py, поддельную модель (заранее записанные ответы) и поддельного
организатора: он присылает задачу, выполняет команды агента в папке на этом
компьютере и изображает MCP-сервер. Потом проверяет, что всё отработало.

    python dev/fake_run.py
"""

import asyncio
import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import websockets

ROOT = Path(__file__).resolve().parent.parent


def free_port():
  with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    return s.getsockname()[1]


# --- поддельная модель ---------------------------------------------------------


def call(name, **args):
  return {"name": name, "arguments": json.dumps(args)}


SCRIPT = [
    [call("bash", command="echo hello && pwd"), call("apps__get_secret")],
    [call("write_file", path="hello.txt", content="secret=42\n"), call("read_file", path="missing.txt")],
    [call("edit_file", path="hello.txt", old_text="42", new_text="42 (checked)")],
    [call("bash", command="echo step 4")],
    [call("bash", command="echo step 5")],
    [call("bash", command="echo step 6")],
    [call("bash", command="echo step 7")],
    [call("bash", command="seq 1 20000")],  # длинный вывод -> обрезка и файл; затем сжатие
    "Done. The answer is in hello.txt and in report.md.",  # report.md нет -> самопроверка заметит
    [call("write_file", path="report.md", content="# Report\nsecret = 42\n")],
    "Done. Deliverables: hello.txt and report.md (secret = 42).",
]


class FakeModel:

  def __init__(self, script, slow_first=0):
    self.script, self.step, self.requests, self.slow_first = list(script), 0, [], slow_first

  def answer(self, body):
    self.requests.append(body)
    last = body["messages"][-1]
    text = last.get("content") if isinstance(last.get("content"), str) else ""
    if "Write notes" in text:
      return self.reply("NOTES: wrote hello.txt with secret=42; ran steps 4-7.")
    if self.slow_first and len(self.requests) == 1:
      time.sleep(self.slow_first)
    if body.get("tool_choice") == "none":
      return self.reply("Summary under time pressure: hello.txt has secret=42.")
    item = self.script[min(self.step, len(self.script) - 1)]
    self.step += 1
    return self.reply(item, prompt_tokens=len(json.dumps(body["messages"])) // 3)

  @staticmethod
  def reply(item, prompt_tokens=1000):
    if isinstance(item, str):
      message, finish = {"role": "assistant", "content": item}, "stop"
    else:
      message = {
          "role": "assistant",
          "content": None,
          "tool_calls": [
              {"id": f"call_{i}_{time.time_ns()}", "type": "function", "function": fn}
              for i, fn in enumerate(item)
          ],
      }
      finish = "tool_calls"
    return {
        "id": "x", "object": "chat.completion", "created": int(time.time()), "model": "fake",
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 10, "total_tokens": prompt_tokens + 10},
    }


def start_model(model):
  class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
      body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
      data = json.dumps(model.answer(body)).encode()
      try:
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
      except (BrokenPipeError, ConnectionResetError):
        pass

    def log_message(self, *a):
      pass

  server = ThreadingHTTPServer(("127.0.0.1", free_port()), Handler)
  threading.Thread(target=server.serve_forever, daemon=True).start()
  return server


# --- поддельный организатор ------------------------------------------------------

MCP_URL = "http://127.0.0.1:8000/mcp/"


def fake_mcp(body):
  msg = json.loads(body)
  if "id" not in msg:
    return 202, b""
  method = msg["method"]
  if method == "initialize":
    result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "apps"}}
  elif method == "tools/list":
    result = {"tools": [{"name": "get_secret", "description": "Return the project's secret number",
                         "inputSchema": {"type": "object", "properties": {}}}]}
  elif method == "tools/call":
    result = {"content": [{"type": "text", "text": "42"}]}
  else:
    return 200, json.dumps({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "no"}}).encode()
  return 200, json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}).encode()


async def evaluate(port, workdir, timeout_sec):
  seen = {"logs": [], "usage": 0, "http": 0}
  async with websockets.connect(f"ws://127.0.0.1:{port}", max_size=None) as ws:
    await ws.send(json.dumps({
        "type": "task", "protocol": 1, "session": "test", "workdir": str(workdir),
        "instruction": "Find the project's secret number and write it to hello.txt.",
        "limits": {"agent_timeout_sec": timeout_sec, "exec_timeout_sec": 600,
                   "max_output_bytes": 100000, "max_write_bytes": 10000000},
        "mcp_servers": [{"name": "apps", "url": MCP_URL, "transport": "streamable-http"}],
    }))
    async for frame in ws:
      m = json.loads(frame)
      kind, rid = m["type"], m.get("id")
      path = lambda p: Path(p) if os.path.isabs(p) else workdir / p
      if kind == "exec":
        p = subprocess.run(["bash", "-c", m["command"]], cwd=workdir, capture_output=True, text=True)
        out = (p.stdout + p.stderr)[:100000]
        r = {"exit_code": p.returncode, "output": out, "truncated": False, "timed_out": False}
      elif kind == "read_file":
        f = path(m["path"])
        r = ({"ok": True, "content_b64": base64.b64encode(f.read_bytes()).decode(), "size": f.stat().st_size,
              "truncated": False} if f.is_file() else {"ok": False, "error": f"no such file: {m['path']}"})
      elif kind == "write_file":
        f = path(m["path"])
        f.parent.mkdir(parents=True, exist_ok=True)
        with open(f, "ab" if m.get("append") else "wb") as fh:
          fh.write(base64.b64decode(m["content_b64"]))
        r = {"ok": True, "size": f.stat().st_size}
      elif kind == "http":
        seen["http"] += 1
        status, body = fake_mcp(base64.b64decode(m.get("body_b64") or b""))
        r = {"ok": True, "status": status, "headers": {"Mcp-Session-Id": "s1", "Content-Type": "application/json"},
             "body_b64": base64.b64encode(body).decode(), "truncated": False}
      elif kind == "log":
        seen["logs"].append(m["text"])
        continue
      elif kind == "usage":
        seen["usage"] += 1
        continue
      elif kind in ("done", "error"):
        seen["end"] = m
        return seen
      else:
        continue
      await ws.send(json.dumps({"type": "result", "id": rid, **r}))
  return seen


async def scenario(name, script, timeout_sec, slow_first=0):
  model = FakeModel(script, slow_first)
  http = start_model(model)
  port = free_port()
  tmp = Path(tempfile.mkdtemp())
  workdir = tmp / "app"
  workdir.mkdir()
  env = {**os.environ, "PORT": str(port), "MODEL_NAME": "fake-model", "OPENAI_API_KEY": "x",
         "OPENAI_BASE_URL": f"http://127.0.0.1:{http.server_address[1]}/v1",
         "OUTPUT_DIR": str(tmp / "outputs"), "COMPACT_AT_TOKENS": "4000"}
  started = time.monotonic()
  proc = subprocess.Popen([sys.executable, str(ROOT / "serve.py")], cwd=ROOT, env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
  try:
    assert "listening" in proc.stdout.readline(), "server did not start"
    startup = time.monotonic() - started
    seen = await asyncio.wait_for(evaluate(port, workdir, timeout_sec), 120)
  finally:
    proc.kill()
    http.shutdown()
  print(f"\n== {name}: server up in {startup:.1f} s, {len(model.requests)} model calls")
  for line in seen["logs"]:
    print("  log:", line[:110])
  print("  final:", seen["end"])
  return seen, model, workdir, tmp


def check(cond, what):
  print(("  OK   " if cond else "  FAIL ") + what)
  return cond


async def main():
  ok = True
  seen, model, workdir, tmp = await scenario("full run", SCRIPT, 3600)
  first = model.requests[0]
  names = [t["function"]["name"] for t in first["tools"]]
  ok &= check(seen["end"]["type"] == "done", "task ends with done")
  ok &= check(seen["end"].get("final_message") == SCRIPT[-1], "final message is the model's last summary")
  ok &= check("apps__get_secret" in names, "MCP tool is offered to the model directly")
  ok &= check(any(m.get("content", "").startswith("42") for m in model.requests[1]["messages"] if m["role"] == "tool"),
              "MCP tool result reaches the model")
  ok &= check((workdir / "hello.txt").read_text() == "secret=42 (checked)\n", "write_file and edit_file work")
  ok &= check(any("no such file" in (m.get("content") or "") for r in model.requests for m in r["messages"]),
              "a failing tool returns an error text instead of crashing")
  ok &= check((tmp / "outputs" / "output_1.txt").is_file(), "long output is saved to a file in the container")
  ok &= check(any("context: replaced" in l for l in seen["logs"]), "long context is replaced by notes")
  ok &= check(any("report.md is named in your summary" in (r["messages"][-1].get("content") or "")
                  for r in model.requests), "self-check catches a missing deliverable")
  ok &= check(seen["usage"] > 0, "token usage is reported")

  seen, model, _, _ = await scenario("time is up", SCRIPT, 246, slow_first=10)
  ok &= check(seen["end"].get("final_message", "").startswith("Summary under time pressure"),
              "near the deadline the agent stops and sends a summary")
  ok &= check(model.requests[-1].get("tool_choice") == "none", "the summary call allows no tools")
  print("\nALL OK" if ok else "\nSOME CHECKS FAILED")
  sys.exit(0 if ok else 1)


if __name__ == "__main__":
  asyncio.run(main())
