#!/usr/bin/env python3
"""Local OpenAI-compatible `/v1/chat/completions` inference worker for `magicd`.

Loads `config/models.yaml` via `ModelRegistry` so `magicd` can stream native
chat, tool-calling, Private GPU (`gemma4-26b-a4b-uncensored`), Private CPU
(`llama-3.1-8b-abliterated`), and `gemini` fallback requests over standard
OpenAI HTTP/SSE (`http://127.0.0.1:8080/v1/chat/completions`) when a standalone
`llama-server` C++ binary is not installed on the host.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _format_messages_as_prompt(messages: list[dict[str, Any]]) -> tuple[str | None, str]:
    system_parts: list[str] = []
    turns: list[str] = []
    for msg in messages:
        role = str(msg.get("role") or "user").strip().lower()
        content = msg.get("content")
        text = "" if content is None else str(content)
        if role == "system":
            if text.strip():
                system_parts.append(text.strip())
        elif role == "user":
            turns.append(text)
        elif role == "assistant":
            if text:
                turns.append(f"Assistant: {text}")
        elif role == "tool":
            tname = msg.get("name") or "tool"
            turns.append(f"[Tool {tname} result]:\n{text}")
    system_str = "\n\n".join(system_parts) if system_parts else None
    prompt_str = turns[-1] if len(turns) == 1 else "\n\n".join(turns)
    return system_str, prompt_str


def main() -> int:
    ap = argparse.ArgumentParser(description="Local OpenAI-compatible GGUF worker for magicd")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--models-yaml", default=str(REPO_ROOT / "config" / "models.yaml"))
    args = ap.parse_args()

    os.chdir(REPO_ROOT)
    from magic_core.magic import vram
    from magic_core.registry import ModelRegistry

    registry = ModelRegistry.from_yaml(args.models_yaml)
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True, name="llama-worker-loop").start()

    def run_coro(coro):
        return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=300.0)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *log_args: Any) -> None:
            return

        def _send_json(self, code: int, obj: dict[str, Any]) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path.startswith("/health"):
                self._send_json(200, {"status": "ok", "ok": True})
                return
            if self.path.startswith("/v1/models"):
                data = [{"id": name, "object": "model"} for name in registry.backends.keys() if name != "magic"]
                self._send_json(200, {"object": "list", "data": data})
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            if not self.path.startswith("/v1/chat/completions"):
                self._send_json(404, {"error": "not found"})
                return

            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                req = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                self._send_json(400, {"error": f"invalid json: {exc}"})
                return

            model_name = str(req.get("model") or registry.primary_model_name() or "gemma4-26b-a4b").strip()
            be = registry.get(model_name) or registry.get(registry.primary_model_name() or "")
            if be is None:
                self._send_json(404, {"error": f"unknown model {model_name!r}"})
                return
            be = getattr(be, "primary", be)

            messages = req.get("messages") or []
            tools = req.get("tools")
            temp = float(req.get("temperature") if req.get("temperature") is not None else 0.7)
            max_tokens = int(req.get("max_tokens") or 1536)
            stream = bool(req.get("stream", False))

            async def _ensure_vram():
                if getattr(be.info, "kind", "") in ("local_gguf", "local_vlm"):
                    await vram.ensure_only(registry, keep=be.info.name)

            try:
                run_coro(_ensure_vram())
            except Exception:
                pass

            if tools and callable(getattr(be, "generate_with_tools", None)):
                try:
                    res = run_coro(
                        be.generate_with_tools(
                            messages=messages,
                            tools=tools,
                            max_tokens=max_tokens,
                            temperature=temp,
                        )
                    )
                except Exception as exc:
                    self._send_json(502, {"error": str(exc)})
                    return
                if res.error:
                    self._send_json(502, {"error": res.error})
                    return

                finish = res.finish_reason or ("tool_calls" if res.tool_calls else "stop")
                content_val = None if (res.tool_calls and not res.text) else res.text
                if not stream:
                    self._send_json(200, {
                        "id": f"chatcmpl-{int(time.time() * 1000)}",
                        "object": "chat.completion",
                        "model": be.info.name,
                        "choices": [{
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": content_val,
                                **({"tool_calls": res.tool_calls} if res.tool_calls else {}),
                            },
                            "finish_reason": finish,
                        }],
                    })
                    return

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                delta: dict[str, Any] = {"role": "assistant", "content": content_val}
                if res.tool_calls:
                    delta["tool_calls"] = [
                        {"index": idx, **tc} for idx, tc in enumerate(res.tool_calls)
                    ]
                chunk = {
                    "model": be.info.name,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                }
                self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return

            system_str, prompt_str = _format_messages_as_prompt(messages)
            if stream and callable(getattr(be, "generate_stream", None)):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()

                q: "queue.Queue[tuple[str, Any]]" = __import__("queue").Queue()

                async def _pump():
                    try:
                        async for piece in be.generate_stream(
                            prompt_str, system=system_str, max_tokens=max_tokens, temperature=temp
                        ):
                            if piece:
                                q.put(("delta", str(piece)))
                        q.put(("done", None))
                    except Exception as exc:
                        q.put(("err", str(exc)))

                asyncio.run_coroutine_threadsafe(_pump(), loop)
                while True:
                    kind, val = q.get()
                    if kind == "delta":
                        frame = {
                            "model": be.info.name,
                            "choices": [{"index": 0, "delta": {"content": val}, "finish_reason": None}],
                        }
                        self.wfile.write(f"data: {json.dumps(frame, ensure_ascii=False)}\n\n".encode("utf-8"))
                        self.wfile.flush()
                    elif kind == "err":
                        err_frame = {
                            "model": be.info.name,
                            "choices": [{"index": 0, "delta": {"content": f"[error: {val}]"}, "finish_reason": "stop"}],
                        }
                        self.wfile.write(f"data: {json.dumps(err_frame, ensure_ascii=False)}\n\n".encode("utf-8"))
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                        break
                    else:
                        end_frame = {
                            "model": be.info.name,
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        }
                        self.wfile.write(f"data: {json.dumps(end_frame)}\n\n".encode("utf-8"))
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                        break
                return

            try:
                gen = run_coro(
                    be.generate(prompt_str, system=system_str, max_tokens=max_tokens, temperature=temp)
                )
            except Exception as exc:
                self._send_json(502, {"error": str(exc)})
                return
            if gen.error:
                self._send_json(502, {"error": gen.error})
                return

            if not stream:
                self._send_json(200, {
                    "id": f"chatcmpl-{int(time.time() * 1000)}",
                    "object": "chat.completion",
                    "model": be.info.name,
                    "choices": [{
                        "index": 0,
                        "message": {"role": "assistant", "content": gen.text},
                        "finish_reason": "stop",
                    }],
                })
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            frame = {
                "model": be.info.name,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": gen.text}, "finish_reason": "stop"}],
            }
            self.wfile.write(f"data: {json.dumps(frame, ensure_ascii=False)}\n\n".encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"[llama-openai-worker] listening on http://{args.host}:{args.port}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
