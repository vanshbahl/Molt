"""Model clients: the gated live Gemini client and an offline replay client.

Both implement ``generate(system, turns, *, purpose) -> dict`` with one result
shape (``_result``). ``GeminiClient`` keeps every gate of
experiments/run_pyjwt_pilot.py and checks them again on every call:

* ``MOLT_NO_NETWORK`` must be unset;
* an API key must be passed or come from the environment / an explicitly named
  env file (``.env`` is never read implicitly);
* the operator must assert that the key's project is on the Free Tier.

The gates are checked before every HTTP request, retries included. Permanent
4xx errors and redirects are never retried or followed. A result is returned
for every request that was sent, including failures, so that it can be retained
and counted. The key is removed from everything a result contains.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Iterable, Optional, Union

from .evidence import sha256_text

API_ROOT = "https://generativelanguage.googleapis.com/v1beta/models"
BLOCKED_FINISH = {"SAFETY", "RECITATION", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII"}
MAX_JSON_DEPTH = 64  # real responses and rules nest under 10 levels; deeper data cannot be re-serialised safely
# Characters that JSON, HTML, URLs and repr() leave alone, so redaction by exact match cannot miss an escaped key.
_KEY_FORMAT = re.compile(r"[A-Za-z0-9._-]+")
USAGE_FIELDS = ("prompt_tokens", "cached_prompt_tokens", "output_tokens", "thinking_tokens", "total_tokens")

LIVE = "live_api"
REPLAY_MEASURED = "replay:measured_run"
REPLAY_TEST = "replay:test_recording"
RECORDINGS_SCHEMA = "molt.recorded_responses.v1"


class NoRequestMade(RuntimeError):
    """The client refused before sending anything; no proposal was consumed."""


class ClientBlocked(NoRequestMade):
    """A live-call gate is closed."""


class ReplayError(NoRequestMade):
    """A recording is exhausted, inconsistent, or belongs to a different prompt."""


# --------------------------------------------------------------------------
# Shared result shape
# --------------------------------------------------------------------------


def empty_usage() -> dict:
    return {k: None for k in USAGE_FIELDS}


def _result(*, source: str, attempts: list, latency_ms=None, error=None, permanent_error=False, **extra) -> dict:
    out = {
        "text": "", "finish_reason": None, "truncated": False, "blocked": False, "usage": empty_usage(),
        "attempts": attempts, "latency_ms": latency_ms, "model_version": None, "error": error,
        "permanent_error": permanent_error, "response_id": None, "raw_response": None, "source": source,
    }
    out.update(extra)
    return out


EMPTY_REPLY = "(empty reply)"  # stands for a model turn without text


def encodable(text: str) -> str:
    """JSON can carry an unpaired surrogate, which no file, hash or log can store as UTF-8."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value) -> list:
    return value if isinstance(value, list) else []


def _text(value) -> Optional[str]:
    return value if isinstance(value, str) else None


def _count(value) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def nested_deeper_than(value, limit: int) -> bool:
    """Whether dicts and lists nest more than ``limit`` levels. Iterative, so it cannot exhaust the stack."""
    level = [value]
    for _ in range(limit + 1):
        level = [v for v in level if isinstance(v, (dict, list))]
        if not level:
            return False
        level = [child for v in level for child in (v.values() if isinstance(v, dict) else v)]
    return True


def extract_response(response: dict) -> dict:
    """Read text, stop reason and usage from a generateContent response.

    A usage field that is omitted or is not a token count is None (unavailable),
    never 0. Fields of an unexpected type are ignored here and stay visible in
    ``raw_response``, so no response body makes this raise.
    """
    candidates = _list(response.get("candidates"))
    first = _dict(candidates[0]) if candidates else {}
    parts = [_dict(p) for p in _list(_dict(first.get("content")).get("parts"))]
    usage = _dict(response.get("usageMetadata"))
    finish = _text(first.get("finishReason"))
    thinking = usage.get("thoughtsTokenCount") if "thoughtsTokenCount" in usage else usage.get("totalThoughtTokens")
    return {
        "text": "".join(_text(p.get("text")) or "" for p in parts if not p.get("thought")),
        "finish_reason": finish,
        "truncated": finish == "MAX_TOKENS",
        "blocked": bool(_dict(response.get("promptFeedback")).get("blockReason")) or finish in BLOCKED_FINISH,
        "model_version": _text(response.get("modelVersion")),
        "response_id": _text(response.get("responseId")),
        "usage": {
            "prompt_tokens": _count(usage.get("promptTokenCount")),
            "cached_prompt_tokens": _count(usage.get("cachedContentTokenCount")),
            "output_tokens": _count(usage.get("candidatesTokenCount")),
            "thinking_tokens": _count(thinking),
            "total_tokens": _count(usage.get("totalTokenCount")),
        },
        "raw_response": response,
    }


# --------------------------------------------------------------------------
# Live client
# --------------------------------------------------------------------------


def load_model_config(path: Union[str, Path]) -> dict:
    """Load a pinned configuration such as experiments/pilot_config.json."""
    return json.loads(Path(path).read_text(encoding="utf-8"))


def read_env_file(path: Union[str, Path], name: str) -> Optional[str]:
    """Return one variable from an explicitly named dotenv file; the environment is not modified."""
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = (s.strip() for s in line.split("=", 1))
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        if key == name:
            return val
    return None


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """urllib would re-send the key header to the redirect target, on any host. A 3xx is returned as it is."""

    def redirect_request(self, *args, **kwargs):
        return None


def urllib_transport(url: str, body: bytes, headers: dict, timeout: float):
    """Return (status_code, response_bytes). Raises OSError on transport failure. Never follows a redirect."""
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.build_opener(_NoRedirects).open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _error_summary(body: bytes, redact: Callable[[str], str]) -> str:
    """A short description of an error body. Redaction comes first: a cut-off key would no longer match."""
    try:
        err = json.loads(body.decode("utf-8")).get("error", {})
        return redact(f"{err.get('status', '')} {err.get('message', '')}".strip())[:500]
    except (ValueError, AttributeError, RecursionError):
        return redact(body.decode("utf-8", "replace"))[:200]


def generation_config(config: dict) -> dict:
    """The generation parameters that are sent with every request."""
    params = config["request_parameters"]
    generation = {
        "temperature": params["temperature"],
        "maxOutputTokens": params["max_output_tokens"],
        "responseMimeType": params.get("response_mime_type", "application/json"),
    }
    if params.get("thinking_config"):
        generation["thinkingConfig"] = params["thinking_config"]
    return generation


def build_payload(config: dict, system: str, turns: list) -> dict:
    """Request body. For one user turn it equals the pilot runner's payload."""
    contents = []
    for turn in turns:
        role = {"assistant": "model"}.get(turn["role"], turn["role"])
        if role not in ("user", "model"):
            raise ValueError(f"unsupported turn role {turn['role']!r}")
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"].append({"text": turn["text"]})  # Gemini expects alternating roles
        else:
            contents.append({"role": role, "parts": [{"text": turn["text"]}]})
    return {"contents": contents, "systemInstruction": {"parts": [{"text": system}]},
            "generationConfig": generation_config(config)}


class GeminiClient:
    """Live client for the single pinned model. Never constructed by the test suite with a real transport."""

    source = LIVE

    def __init__(self, config: dict, *, api_key: Optional[str], free_tier_confirmed: bool = False,
                 transport: Callable = urllib_transport, sleep: Callable = time.sleep,
                 clock: Callable = time.monotonic):
        self.config = config
        self.model_requested = config["model_id"]
        self.generation_config = generation_config(config)
        self.free_tier_confirmed = free_tier_confirmed is True
        self.requests_sent = 0
        self._api_key = (api_key or "").strip()
        self._transport, self._sleep, self._clock = transport, sleep, clock
        self._last_request = None
        quotas = config.get("price_schedule", {}).get("quotas", {})
        self._min_gap_s = 60.0 / max(1, quotas.get("requests_per_minute") or 1)
        self._max_requests = quotas.get("requests_per_day")

    @classmethod
    def from_env(cls, config: dict, *, env_file: Union[str, Path, None] = None, free_tier_confirmed: bool = False,
                 **kwargs) -> "GeminiClient":
        """Take the key from the environment, else from ``env_file`` if one is named."""
        if os.environ.get("MOLT_NO_NETWORK"):
            raise ClientBlocked("MOLT_NO_NETWORK is set; refusing to contact the model API")
        name = config.get("credential_env", "GEMINI_API_KEY")
        key = os.environ.get(name) or (read_env_file(env_file, name) if env_file else None)
        client = cls(config, api_key=key, free_tier_confirmed=free_tier_confirmed, **kwargs)
        client.check_gates()
        return client

    def check_gates(self) -> None:
        if os.environ.get("MOLT_NO_NETWORK"):
            raise ClientBlocked("MOLT_NO_NETWORK is set; refusing to contact the model API")
        if not self._api_key:
            raise ClientBlocked(f"{self.config.get('credential_env', 'GEMINI_API_KEY')} is not set")
        if not _KEY_FORMAT.fullmatch(self._api_key):
            raise ClientBlocked(f"{self.config.get('credential_env', 'GEMINI_API_KEY')} is malformed: it may contain only "
                                "letters, digits, '.', '_' and '-' (the value is not shown)")
        if not self.free_tier_confirmed:
            raise ClientBlocked("live calls require the operator to confirm that the key's project is on the Free Tier "
                                "(no billing account); the API cannot report this")
        if self._max_requests is not None and self.requests_sent >= self._max_requests:
            raise ClientBlocked(f"configured daily request ceiling reached ({self._max_requests})")

    def _wait_for_slot(self, minimum: float = 0.0) -> None:
        wait = minimum
        if self._last_request is not None:
            wait = max(wait, self._min_gap_s - (self._clock() - self._last_request))
        if wait > 0:
            self._sleep(wait)

    def _redact(self, value):
        """Remove the key from every string in a JSON-like value."""
        if isinstance(value, str):
            return value.replace(self._api_key, "[REDACTED]")
        if isinstance(value, dict):
            return {self._redact(k): self._redact(v) for k, v in value.items()}
        return [self._redact(v) for v in value] if isinstance(value, list) else value

    def generate(self, system: str, turns: list, *, purpose: str) -> dict:
        self.check_gates()
        policy = self.config["retry_and_timeout_policy"]
        max_retries = policy["max_transport_retries_per_request"]
        url = f"{API_ROOT}/{self.model_requested}:generateContent"
        headers = {"x-goog-api-key": self._api_key, "content-type": "application/json"}
        body = json.dumps(build_payload(self.config, system, turns)).encode("utf-8")
        attempts = []
        for attempt in range(max_retries + 1):
            self._wait_for_slot(2 ** attempt if attempt else 0)
            try:
                self.check_gates()
            except ClientBlocked as exc:
                if not attempts:
                    raise
                return _result(source=self.source, attempts=attempts,
                               error=f"stopped after {len(attempts)} attempts ({attempts[-1]['error']}): {exc}")
            self._last_request = self._clock()
            self.requests_sent += 1
            rejected = False
            start = time.perf_counter()
            try:
                status, data = self._transport(url, body, headers, policy["request_timeout_seconds"])
            except (OSError, http.client.HTTPException) as exc:
                status, data, detail = None, b"", self._redact(f"transport error: {exc}")
            except ValueError as exc:  # urllib rejected the request itself, so a retry cannot help
                status, data, detail = None, b"", self._redact(f"request rejected locally: {type(exc).__name__}: {exc}")
                rejected = True
            else:
                detail = None if status == 200 else _error_summary(data, self._redact)
            latency_ms = round((time.perf_counter() - start) * 1000, 2)
            attempts.append({"attempt": attempt + 1, "http_status": status, "latency_ms": latency_ms,
                             "error": detail})
            if status == 200:
                return self._success(data, attempts, latency_ms)
            if rejected or (status is not None and status != 429 and status < 500):
                return _result(source=self.source, attempts=attempts, permanent_error=True,
                               error=detail if rejected else f"HTTP {status} (permanent, not retried): {detail}")
        return _result(source=self.source, attempts=attempts,
                       error=f"gave up after {len(attempts)} attempts: {attempts[-1]['error']}")

    def _success(self, data: bytes, attempts: list, latency_ms: float) -> dict:
        try:
            response = json.loads(data.decode("utf-8"))
            if not isinstance(response, dict):
                raise ValueError("body is not a JSON object")
            if nested_deeper_than(response, MAX_JSON_DEPTH):
                raise ValueError(f"body nests more than {MAX_JSON_DEPTH} levels")
            return _result(source=self.source, attempts=attempts, latency_ms=latency_ms,
                           **extract_response(self._redact(response)))
        except Exception as exc:  # including RecursionError: whatever the body is, the attempt must be retained
            # The request may have been served, so it is reported rather than silently re-sent.
            return _result(source=self.source, attempts=attempts, latency_ms=latency_ms,
                           error=self._redact(f"HTTP 200 with an unreadable body: {exc}"),
                           raw_response={"undecodable_body": self._redact(data.decode("utf-8", "replace"))[:4000]})


# --------------------------------------------------------------------------
# Replay client
# --------------------------------------------------------------------------


class ReplayClient:
    """Return recorded responses in order. Makes no request and never repeats one.

    Every result carries ``source`` so replayed output cannot be mistaken for a
    new measurement.
    """

    free_tier_confirmed = False

    def __init__(self, results: Iterable[dict], *, source: str, model_requested: Optional[str] = None,
                 recorded_prompt: Optional[dict] = None, generation_config: Optional[dict] = None):
        self._results = list(results)
        self._next = 0
        self.source = source
        self.model_requested = model_requested
        self.generation_config = generation_config
        self._recorded_prompt = recorded_prompt
        self.requests = []  # what the caller asked, for inspection

    @classmethod
    def from_responses(cls, responses: Union[str, Path, Iterable[dict]]) -> "ReplayClient":
        """Replay raw generateContent bodies, or ``{"error": str, "permanent": bool}`` entries.

        Accepts an iterable or a ``molt.recorded_responses.v1`` JSON file.
        """
        if isinstance(responses, (str, Path)):
            data = json.loads(Path(responses).read_text(encoding="utf-8"))
            if _dict(data).get("schema") != RECORDINGS_SCHEMA:
                raise ReplayError(f"{responses}: expected schema {RECORDINGS_SCHEMA!r}")
            responses = data["responses"]
        results = []
        for r in responses:
            if "error" in r:
                attempt = {"attempt": 1, "http_status": r.get("http_status"), "latency_ms": None, "error": r["error"]}
                results.append(_result(source=REPLAY_TEST, attempts=[attempt], error=r["error"],
                                       permanent_error=bool(r.get("permanent"))))
            else:
                attempt = {"attempt": 1, "http_status": 200, "latency_ms": None, "error": None}
                results.append(_result(source=REPLAY_TEST, attempts=[attempt], **extract_response(r)))
        return cls(results, source=REPLAY_TEST)

    @classmethod
    def from_measured_run(cls, path: Union[str, Path], *, replicates: Optional[Iterable[int]] = None,
                          check_prompt: bool = True) -> "ReplayClient":
        """Replay replicates of one experiments/measured_runs/*.json file, failures included.

        The response is read again from the retained raw data and must equal the
        recorded text. With ``check_prompt`` the first request must have the same
        system prompt and user content as the recording.
        """
        run = json.loads(Path(path).read_text(encoding="utf-8"))
        wanted = None if replicates is None else set(replicates)
        results = []
        for rep in run["replicates"]:
            if wanted is not None and rep["replicate"] not in wanted:
                continue
            origin = {"file": Path(path).name, "run_id": run["run_id"], "replicate": rep["replicate"]}
            if rep.get("raw_path"):  # run_claude_pilot.py keeps each client result in its own file
                saved = json.loads((Path(path).parent / rep["raw_path"]).read_text(encoding="utf-8"))["response"]
                if saved["text"] != rep["response_text"]:
                    raise ReplayError(f"{path}: replicate {rep['replicate']} text differs from its raw response")
                results.append({**saved, "source": REPLAY_MEASURED, "replayed_from": origin})
                continue
            if rep["request_status"] == "ok":
                info = extract_response(rep["raw_response"])
                if info["text"] != rep["response_text"]:
                    raise ReplayError(f"{path}: replicate {rep['replicate']} text differs from its raw response")
                results.append(_result(source=REPLAY_MEASURED, attempts=rep["attempts"], latency_ms=rep["latency_ms"],
                                       replayed_from=origin, **info))
            else:
                results.append(_result(source=REPLAY_MEASURED, attempts=rep["attempts"], error=rep["error"],
                                       permanent_error=rep["request_status"] == "permanent_error",
                                       replayed_from=origin))
        prompt = dict(run["prompt"])
        if "turn_sha256" in prompt:
            prompt["user_content_sha256"], = prompt["turn_sha256"]  # pilots send one user turn
        return cls(results, source=REPLAY_MEASURED, model_requested=run["model_requested"],
                   recorded_prompt=prompt if check_prompt else None,
                   generation_config=run.get("request_parameters") or run.get("generation_config"))

    def _check_prompt(self, system: str, turns: list) -> None:
        if self._recorded_prompt is None:
            return
        same = (len(turns) == 1 and sha256_text(system) == self._recorded_prompt["system_prompt_sha256"]
                and sha256_text(turns[0]["text"]) == self._recorded_prompt["user_content_sha256"])
        if not same:
            raise ReplayError("the recorded response answers a different prompt")

    def generate(self, system: str, turns: list, *, purpose: str) -> dict:
        if self._next >= len(self._results):
            raise ReplayError(f"recording exhausted after {len(self._results)} response(s)")
        self._check_prompt(system, turns)
        result = self._results[self._next]
        self._next += 1
        self.requests.append({"system": system, "turns": [dict(t) for t in turns], "purpose": purpose})
        return json.loads(json.dumps(result))  # callers cannot modify the recording
