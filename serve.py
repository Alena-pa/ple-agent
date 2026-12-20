"""Точка входа: WebSocket-сервер на $PORT. На каждую задачу вызывает harness.solve."""

import harness
import taskbridge

if __name__ == "__main__":
  taskbridge.run(harness.solve)
