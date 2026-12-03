"""The worker's connection to Claude, with a record/replay test mode.

LLM_MODE selects the behaviour:
  live    call the Claude API every time (needs ANTHROPIC_API_KEY)
  record  call the Claude API and save each answer under LLM_FIXTURES_DIR
  replay  never call the API; answer from the saved files (the default)

Saved answers are keyed by a hash of the (system, user) prompt text, with
case and whitespace normalised so "Create an inventory tracking system" and
"create an inventory tracking system" share one answer.
"""

import hashlib
import json
import logging
import os
import re
import time
from typing import Any, Dict

log = logging.getLogger("worker.llm")

MODEL = os.environ.get("LLM_MODEL", "claude-opus-5-5")
MODE = os.environ.get("LLM_MODE", "replay")
FIXTURES_DIR = os.environ.get("LLM_FIXTURES_DIR", "/app/fixtures/llm")
# Replay answers arrive in milliseconds, too fast to kill a worker mid-task
# in the failure demo. This makes each replayed answer take this long.
REPLAY_DELAY = float(os.environ.get("LLM_REPLAY_DELAY", "0"))


class LLMError(Exception):
    """A failed call that is worth retrying."""


class PermanentLLMError(Exception):
    """A failed call that would fail the same way again."""


class ReplayMiss(PermanentLLMError):
    """Replay mode has no saved answer for this prompt."""


def _normalise(text: str) -> str:
    return " ".join(text.lower().split())


def fixture_key(system: str, user: str) -> str:
    blob = json.dumps({"system": _normalise(system), "user": _normalise(user)})
    return hashlib.sha256(blob.encode()).hexdigest()[:20]


def fixture_path(system: str, user: str) -> str:
    return os.path.join(FIXTURES_DIR, fixture_key(system, user) + ".json")


def save_fixture(system: str, user: str, response: str, tag: str) -> str:
    path = fixture_path(system, user)
    os.makedirs(FIXTURES_DIR, exist_ok=True)
    with open(path, "w") as f:
        json.dump({"tag": tag, "model": MODEL, "system": system, "user": user, "response": response}, f, indent=2)
    return path


def extract_json(text: str) -> Dict[str, Any]:
    """Parse the JSON object in a reply, tolerating stray code fences."""
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise LLMError("reply contained no JSON object")
    try:
        value = json.loads(text[start:end + 1])
    except json.JSONDecodeError as exc:
        raise LLMError("reply was not valid JSON: %s" % exc)
    if not isinstance(value, dict):
        raise LLMError("reply was not a JSON object")
    return value


class LLM:
    def __init__(self, mode: str = MODE):
        if mode not in ("live", "record", "replay"):
            raise ValueError("LLM_MODE must be live, record or replay")
        self.mode = mode
        self._client = None
        if mode != "replay":
            import anthropic
            self._anthropic = anthropic
            self._client = anthropic.Anthropic(max_retries=2, timeout=300)

    def complete(self, system: str, user: str, tag: str = "") -> str:
        if self.mode == "replay":
            path = fixture_path(system, user)
            if not os.path.exists(path):
                raise ReplayMiss(
                    "no saved answer for this %s prompt (%s). Run the worker with "
                    "LLM_MODE=record once to save one." % (tag or "LLM", os.path.basename(path))
                )
            if REPLAY_DELAY > 0:
                time.sleep(REPLAY_DELAY)
            with open(path) as f:
                return json.load(f)["response"]

        text = self._call_claude(system, user)
        if self.mode == "record":
            log.info("recorded %s answer to %s", tag, save_fixture(system, user, text, tag))
        return text

    def _call_claude(self, system: str, user: str) -> str:
        anthropic = self._anthropic
        try:
            # Streaming keeps long generations clear of HTTP timeouts.
            with self._client.messages.stream(
                model=MODEL,
                max_tokens=32000,
                system=system,
                messages=[{"role": "user", "content": user}],
                extra_headers={"anthropic-beta": "server-side-fallback-2026-07-01"},
                extra_body={"output_config": {"effort": "low"}, "fallbacks": "default"},
            ) as stream:
                message = stream.get_final_message()
        except anthropic.RateLimitError as exc:
            raise LLMError("rate limited: %s" % exc)
        except anthropic.APIStatusError as exc:
            if exc.status_code >= 500:
                raise LLMError("Claude API error %d" % exc.status_code)
            raise  # 4xx other than 429: a bug in the request, not worth retrying
        except anthropic.APIConnectionError as exc:
            raise LLMError("could not reach the Claude API: %s" % exc)

        if message.stop_reason == "refusal":
            raise PermanentLLMError("Claude declined the request")
        if message.stop_reason == "max_tokens":
            raise LLMError("reply was cut off at max_tokens")
        return "".join(block.text for block in message.content if block.type == "text")
