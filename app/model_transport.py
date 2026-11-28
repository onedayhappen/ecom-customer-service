# 文件说明：模型通道抽象，支持标准 API、离线代答与历史 codex CLI。
"""Model transports shared by the evaluation runners and the RSI tuner.

A transport is anything exposing ``chat.completions.create(**request)``. The
runner used to construct the Codex CLI adapter directly, which made a whole
evaluation depend on one specific executable being installed and logged in. The
factory below removes that coupling and lets the same loop run against a normal
OpenAI-compatible endpoint, or offline with answers supplied out of band.

``api``
    A standard OpenAI-compatible endpoint, configured by ``settings``.
``manual``
    File-mediated. The request is recorded, the answer is read back from disk.
    Used for offline evaluation and for runs a human wants to inspect call by call.
``codex``
    The legacy CLI subprocess, kept so existing recorded runs stay reproducible.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

REQUEST = "request.json"
RESPONSE = "response.json"

TRANSPORTS = ("api", "manual", "codex")


class AwaitingResponse(RuntimeError):
    """A recorded request has no answer yet.

    Carries the directory to write ``response.json`` into so the operator does not
    have to guess which of several numbered calls is outstanding.
    """

    def __init__(self, directory):
        super().__init__("awaiting_response")
        self.directory = Path(directory)
        self.response_path = self.directory / RESPONSE

    def __str__(self):
        return f"awaiting_response: {self.response_path}"


class RequestMismatch(ValueError):
    """A replayed request differs from the one already recorded on disk."""

    def __init__(self, directory):
        super().__init__("request_mismatch")
        self.directory = Path(directory)


def _canonical(request):
    return json.dumps(request, ensure_ascii=False, sort_keys=True, default=str)


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _envelope(payload):
    """Wrap a recorded answer in the attribute-access shape callers expect.

    The agent loop reads ``response.choices[0].message.tool_calls[0].function``,
    so returning the raw dict made ``manual`` usable only by callers that read
    ``["choices"]`` explicitly — which is why it had only ever driven the Tuner.
    Building the same tree with namespaces keeps this transport a drop-in for the
    ReAct loop without pulling in a schema dependency.
    """
    choices = []
    for item in payload.get("choices") or []:
        message = dict(item.get("message") or {})
        calls = message.get("tool_calls") or []
        message["tool_calls"] = [
            SimpleNamespace(id=call.get("id") or f"manual-{index}",
                            type="function",
                            function=SimpleNamespace(name=(call.get("function") or {}).get("name"),
                                                     arguments=(call.get("function") or {}).get("arguments")))
            for index, call in enumerate(calls)
        ] or None
        choices.append(SimpleNamespace(index=item.get("index", 0),
                                       finish_reason=item.get("finish_reason"),
                                       message=SimpleNamespace(**message)))
    return SimpleNamespace(choices=choices)


class ManualClient:
    """Chat Completions client whose answers are supplied out of band.

    ``create`` never calls a model. It records the request, then either replays the
    answer already on disk or raises :class:`AwaitingResponse`.

    Replay is deliberately strict: an existing ``request.json`` that no longer
    matches the request being made means the run has diverged, and answering the
    old question would silently feed the caller a response to something else.
    """

    def __init__(self, output, role="model"):
        self.output = Path(output).resolve()
        self.output.mkdir(parents=True, exist_ok=True)
        self.role = role
        self.count = 0
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def _next(self):
        self.count += 1
        directory = self.output / f"{self.role}-{self.count:03d}"
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def create(self, **request):
        directory = self._next()
        path = directory / REQUEST
        canonical = _canonical(request)
        if path.is_file():
            if _canonical(_read(path)) != canonical:
                raise RequestMismatch(directory)
        else:
            path.write_text(json.dumps(request, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        answer_path = directory / RESPONSE
        if not answer_path.is_file():
            raise AwaitingResponse(directory)
        return _envelope(_read(answer_path))


def answer(directory, content=None, *, tool_calls=None, finish_reason=None):
    """Record an assistant message for one request.

    Kept beside the client so the response envelope has exactly one definition:
    a hand-written envelope with a mistyped ``choices`` key would look like an
    empty answer and be retried rather than reported. ``tool_calls`` is what makes
    this usable for the agent loop as well as for the Tuner's single JSON reply.
    """
    directory = Path(directory)
    if not (directory / REQUEST).is_file():
        raise FileNotFoundError(directory / REQUEST)
    calls = [{"id": call.get("id") or f"manual-{index}", "type": "function",
              "function": {"name": call["name"], "arguments": call.get("arguments") or "{}"}}
             for index, call in enumerate(tool_calls or [])]
    envelope = {
        "choices": [{
            "index": 0,
            "finish_reason": finish_reason or ("tool_calls" if calls else "stop"),
            "message": {"role": "assistant", "content": content, "tool_calls": calls or None},
        }]
    }
    (directory / RESPONSE).write_text(json.dumps(envelope, ensure_ascii=False, indent=2), encoding="utf-8")
    return directory / RESPONSE


def build(kind, directory, role="model"):
    """Return a Chat Completions client for ``kind``."""
    if kind == "manual":
        return ManualClient(directory, role)
    if kind == "codex":
        from app.evaluation.agent.codex_client import CodexClient

        return CodexClient(directory, role)
    if kind == "api":
        from openai import OpenAI

        from app.config.settings import settings

        if not settings.openai_api_key:
            raise ValueError("transport_api_key_missing")
        return OpenAI(
            api_key=settings.openai_api_key,
            base_url=settings.openai_base_url,
            timeout=settings.llm_timeout_seconds,
            max_retries=0,
        )
    raise ValueError(f"transport_unknown:{kind}")
