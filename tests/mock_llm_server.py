"""Мок-сервер OpenAI API (Chat Completions, стриминг и не-стриминг) для тестов.

Сценарий по числу запросов:
  1 — вызов инструмента search_docs,
  2 — текстовый черновик,
  3 — structured-вердикт критика (final_result),
  4+ — финальный текст.

GET …/models — список моделей; сценарий задаётся переменными MOCK_MODELS*
(см. tests/test_model_list.py).
"""
import json
import os
import sys
import time

from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

state = {"turn": 0, "failures_remaining": int(os.getenv("MOCK_502_FAILURES", "0"))}


def _tool_chunk(name, args, tool_id=None):
    tool_id = tool_id or f"t{state['turn']}"
    return {
        "delta": {
            "tool_calls": [
                {
                    "index": 0,
                    "id": tool_id,
                    "type": "function",
                    "function": {"name": name, "arguments": args},
                }
            ]
        }
    }


def _text_chunk(text):
    return {"delta": {"content": text}}


def _sse_response(chunks, finish):
    for chunk in chunks:
        obj = {
            "id": "chatcmpl-mock",
            "object": "chat.completion.chunk",
            "model": "mock-model",
            "choices": [{"index": 0, "finish_reason": None, **chunk}],
        }
        yield b"data: " + json.dumps(obj).encode() + b"\n\n"
    obj = {
        "id": "chatcmpl-mock",
        "object": "chat.completion.chunk",
        "model": "mock-model",
        "choices": [{"index": 0, "finish_reason": finish, "delta": {}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
    }
    yield b"data: " + json.dumps(obj).encode() + b"\n\n"
    yield b"data: [DONE]\n\n"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json_completion(self, chunks, finish):
        content = ""
        tool_calls = []
        for c in chunks:
            delta = c.get("delta") or {}
            if delta.get("content"):
                content += delta["content"]
            for tc in delta.get("tool_calls") or []:
                tool_calls.append(
                    {
                        "id": tc.get("id", "t1"),
                        "type": "function",
                        "function": {
                            "name": tc["function"]["name"],
                            "arguments": tc["function"]["arguments"],
                        },
                    }
                )
        message = {"role": "assistant", "content": content}
        fm = "tool_calls" if tool_calls else finish
        if tool_calls:
            message["tool_calls"] = tool_calls
        return {
            "id": "chatcmpl-mock",
            "object": "chat.completion",
            "model": "mock-model",
            "choices": [{"index": 0, "finish_reason": fm, "message": message}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
        }

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body_raw = self.rfile.read(length)
        try:
            body = json.loads(body_raw)
        except Exception:
            body = {}
        streaming = bool(body.get("stream")) or "text/event-stream" in self.headers.get(
            "Accept", ""
        )
        # MOCK_FAIL_ALL=1 — каждый вызов модели падает с 502 (для e2e-теста лога ошибок LLM).
        if self.path.endswith("/chat/completions") and os.getenv("MOCK_FAIL_ALL") == "1":
            payload = json.dumps(
                {
                    "error": {
                        "message": "MOCK-FAIL-ALL-MARKER",
                        "type": "provider_unavailable",
                        "code": 502,
                    }
                }
            ).encode()
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Retry-After-Ms", "1")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if self.path.endswith("/chat/completions") and any(
            message.get("content") == "Reply with exactly: HEALTH_OK"
            for message in body.get("messages", [])
        ):
            if state["failures_remaining"] > 0:
                state["failures_remaining"] -= 1
                payload = json.dumps(
                    {
                        "error": {
                            "message": "Upstream error from Nvidia: Internal server error",
                            "type": "provider_unavailable",
                            "code": 502,
                        }
                    }
                ).encode()
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.send_header("Retry-After-Ms", "1")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            payload = json.dumps(
                self._json_completion([_text_chunk("HEALTH_OK")], "stop")
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        tools = body.get("tools") or []
        tool_names = {
            tool.get("function", {}).get("name")
            for tool in tools
            if isinstance(tool, dict)
        }
        final_tool = next(
            (
                t["function"]["name"]
                for t in tools
                if isinstance(t, dict) and "final" in (t.get("function", {}).get("name") or "")
            ),
            "final_result",
        )
        if self.path.endswith("/chat/completions"):
            state["turn"] += 1
            turn = state["turn"]
            if os.getenv("MOCK_DELEGATION") == "1":
                messages = body.get("messages") or []
                last_user = max(
                    (
                        index
                        for index, message in enumerate(messages)
                        if message.get("role") == "user"
                    ),
                    default=-1,
                )
                calls_since_user = [
                    call.get("function", {}).get("name")
                    for message in messages[last_user + 1 :]
                    if message.get("role") == "assistant"
                    for call in message.get("tool_calls") or []
                ]
                latest_user_content = (
                    messages[last_user].get("content", "")
                    if last_user >= 0
                    else ""
                )
                has_delegated = any(
                    message.get("role") == "assistant"
                    and any(
                        call.get("function", {}).get("name") == "delegate_task"
                        for call in message.get("tool_calls") or []
                    )
                    for message in messages
                )
                is_child_prompt = (
                    latest_user_content == "Найди сведения по запросу пользователя."
                )
                is_writer_prompt = "Напиши финальный ответ" in latest_user_content
                if final_tool in tool_names:
                    args = json.dumps(
                        {
                            "is_sufficient": True,
                            "missing_info": [],
                            "search_queries": [],
                            "comments": "фактов достаточно",
                        }
                    )
                    chunks = [_tool_chunk(final_tool, args)]
                elif (
                    not has_delegated
                    and not is_child_prompt
                    and not is_writer_prompt
                ):
                    args = json.dumps(
                        {
                            "agent_name": os.getenv(
                                "MOCK_DELEGATION_AGENT", "tflex_docs_researcher"
                            ),
                            "task": "Найди сведения по запросу пользователя.",
                        }
                    )
                    chunks = [_tool_chunk("delegate_task", args)]
                elif (
                    os.getenv("MOCK_SKILL_LOADING") == "1"
                    and "load_capability" in tool_names
                    and "load_capability" not in calls_since_user
                    and (is_child_prompt or is_writer_prompt)
                ):
                    args = json.dumps({"id": "tflex-cad-3d-modeling"})
                    chunks = [_tool_chunk("load_capability", args)]
                elif is_writer_prompt:
                    chunks = [_text_chunk(
                        "Ответ подготовлен на основании фактов субагента."
                    )]
                else:
                    chunks = [_text_chunk(
                        "ФАКТЫ:\n- Субагент вернул сведения о макросах (macro.md:12)\n"
                        "ПРОБЕЛЫ: нет"
                    )]
            elif turn == 1:
                args = json.dumps({"pattern": "SplineConstruction", "literal": True})
                chunks = [_tool_chunk("search_docs", args)]
            elif turn == 2:
                chunks = [_text_chunk(
                    "ФАКТЫ:\n- SplineConstruction подтверждён (000f2ea4…)\nПРОБЕЛЫ: нет"
                )]
            elif turn == 3:
                args = json.dumps(
                    {
                        "is_sufficient": True,
                        "missing_info": [],
                        "search_queries": [],
                        "comments": "фактов достаточно",
                    }
                )
                chunks = [_tool_chunk(final_tool, args)]
            else:
                chunks = [_text_chunk("Ответ готов. ```csharp\nvar doc = TFlex.Application.ActiveDocument;\n```")]
            finish = (
                "tool_calls"
                if any("tool_calls" in (c.get("delta") or {}) for c in chunks)
                else "stop"
            )
            if streaming:
                payload = b"".join(_sse_response(chunks, finish))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            else:
                obj = self._json_completion(chunks, finish)
                payload = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

    def _respond(self, status, content_type, body):
        # Клиент мог уйти по таймауту (MOCK_MODELS_DELAY) — это не ошибка теста.
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    def _models_page(self, query):
        ids = [item.strip() for item in os.getenv("MOCK_MODELS", "mock-model").split(",")]
        # Пустой элемент — запись без id (провайдер вернул мусор).
        data = [
            {"id": model, "object": "model", "created": 0, "owned_by": "mock"}
            if model
            else {"object": "model", "created": 0, "owned_by": "mock"}
            for model in ids
        ]
        has_more = False
        page_size = int(os.getenv("MOCK_MODELS_PAGE_SIZE", "0") or 0)
        if page_size:
            start = 0
            after = (parse_qs(query).get("after") or [""])[0]
            if after and os.getenv("MOCK_MODELS_IGNORE_AFTER") != "1":
                start = next((i for i, model in enumerate(ids) if model == after), -1) + 1
            data = data[start : start + page_size]
            has_more = start + page_size < len(ids)
        return {
            "object": "list",
            "data": data,
            "has_more": has_more,
            "first_id": data[0].get("id") if data else None,
            "last_id": data[-1].get("id") if data else None,
        }

    def do_GET(self):
        state["models_requests"] = state.get("models_requests", 0) + 1
        state["models_auth"] = self.headers.get("Authorization")
        if os.getenv("MOCK_MODELS_DELAY"):
            time.sleep(float(os.getenv("MOCK_MODELS_DELAY", "0")))
        url = urlsplit(self.path)
        status, content_type = 200, "application/json"
        if not url.path.endswith("/models"):
            status, payload = 404, {"error": {"message": "Not found"}}
        elif os.getenv("MOCK_MODELS_STATUS"):
            status = int(os.getenv("MOCK_MODELS_STATUS", "500"))
            message = "MOCK-MODELS-STATUS"
            if os.getenv("MOCK_MODELS_ECHO_KEY") == "1":
                # провайдер повторил ключ в тексте ошибки
                message = "upstream rejected token " + (state["models_auth"] or "").removeprefix(
                    "Bearer "
                )
            payload = {
                "error": {
                    "message": message,
                    "type": "provider_unavailable",
                    "code": status,
                }
            }
        elif os.getenv("MOCK_MODELS_RAW_HTML") == "1":
            # Веб-сервер вместо API: 200, но не JSON
            self._respond(200, "text/html", b"<html>not json</html>")
            return
        elif os.getenv("MOCK_MODELS_RAW"):
            # Произвольное тело с типом JSON; <empty> — пустое тело
            raw = os.getenv("MOCK_MODELS_RAW")
            self._respond(
                200, "application/json", b"" if raw == "<empty>" else raw.encode()
            )
            return
        else:
            payload = self._models_page(url.query)
        self._respond(status, content_type, json.dumps(payload).encode())


def serve(port=3999):
    server = HTTPServer(("127.0.0.1", port), Handler)
    server.serve_forever()


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 3999
    serve(port)
