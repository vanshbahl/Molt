"""Live client that asks a pinned Claude model through the Claude Code CLI.

It uses the operator's claude.ai subscription, never an API key: the CLI runs
with a small fixed environment, so ``ANTHROPIC_API_KEY`` and similar variables
cannot reach it, and any other sign-in method is refused. Each call is a new
process in an empty directory with no tools, settings, project files or saved
session, so the model sees only the prompt (plus what the CLI itself adds).

Gates, checked before every call:

* ``MOLT_NO_NETWORK`` must be unset;
* the CLI must be new enough for the pinned model and signed in with claude.ai;
* the operator must assert that usage credits are off, because past the plan
  limit they cost money;
* no earlier call reported that a plan limit is near or reached, or that usage
  credits are being used.

``ClaudeConversationClient`` in claude_conversation.py adds multi-turn use.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from typing import Callable, Optional

from .client import (LIVE, MAX_JSON_DEPTH, ClientBlocked, _count, _dict, _list, _result, _text, nested_deeper_than)

ENV_PASSED = ("HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR", "CLAUDE_CONFIG_DIR")  # nothing that can carry a credential
LOCAL_TRIES, LOCAL_WAIT_S = 3, 1  # for commands that ask the CLI about itself and send no prompt
ZERO_COST_BASIS = "operator_assertion: claude.ai subscription with usage credits off; not a measurement"
PERMANENT_HTTP = (400, 401, 402, 403, 404, 413, 422)
PERMANENT_ERRORS = ("authentication_failed", "oauth_org_not_allowed", "billing_error", "account_on_hold",
                    "invalid_request", "model_not_found")
INIT_FIELDS = ("model", "tools", "mcp_servers", "apiKeySource", "claude_code_version", "output_style", "plugins", "skills")


def run_process(argv: list, stdin: bytes, env: dict, cwd: str, timeout: float) -> tuple:
    """Return (exit_code, stdout, stderr). Raises OSError or subprocess.TimeoutExpired."""
    done = subprocess.run(argv, input=stdin, env=env, cwd=cwd, timeout=timeout, capture_output=True)
    return done.returncode, done.stdout, done.stderr


def parse_version(text: str) -> tuple:
    match = re.match(r"\s*(\d+)\.(\d+)\.(\d+)", text)
    return tuple(map(int, match.groups())) if match else ()


def build_prompt(turns: list) -> str:
    """One CLI call carries one user message, so consecutive user turns are joined."""
    if not turns or any(t["role"] != "user" for t in turns):
        raise ValueError("the Claude Code client accepts user turns only")
    return "\n\n".join(t["text"] for t in turns)


def parse_events(stdout: bytes) -> list:
    """The JSON objects of a stream-json run. Diagnostic lines that are not JSON objects are skipped."""
    events = []
    for line in stdout.decode("utf-8", "replace").splitlines():
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(event, dict) and not nested_deeper_than(event, MAX_JSON_DEPTH):
            events.append(event)
    return events


def _usage(result: dict) -> dict:
    """Token counts in the shared shape. The CLI counts thinking inside output_tokens; here they are separate."""
    usage = _dict(result.get("usage"))
    fresh, written, read = (_count(usage.get(k)) for k in
                            ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    output = _count(usage.get("output_tokens"))
    thinking = _count(_dict(usage.get("output_tokens_details")).get("thinking_tokens"))
    prompt = None if None in (fresh, written, read) else fresh + written + read
    if output is not None and thinking is not None and thinking <= output:
        visible = output - thinking
    else:
        visible, thinking = output, None
    return {"prompt_tokens": prompt, "cached_prompt_tokens": read, "output_tokens": visible,
            "thinking_tokens": thinking, "total_tokens": None if None in (prompt, output) else prompt + output}


class ClaudeCodeClient:
    """``generate(system, turns, *, purpose)`` with the same result shape as ``GeminiClient``."""

    source = LIVE
    zero_cost_basis = ZERO_COST_BASIS

    def __init__(self, config: dict, *, usage_credits_off: bool = False, max_calls: Optional[int] = None,
                 executable: Optional[str] = None, runner: Callable = run_process):
        params = config["request_parameters"]
        self.config = config
        self.model_requested = config["model_id"]
        self.usage_credits_off = usage_credits_off is True
        self.max_calls = config["limits"]["max_calls_per_run"] if max_calls is None else max_calls
        self.requests_sent = 0
        self.cli_version = None
        self.limit_notice = None  # set when the CLI reports that a plan limit is near or reached
        self.paid_usage_reported = False  # the CLI contradicted the operator's assertion
        self._params = params
        self._executable = executable or shutil.which(config.get("executable", "claude"))
        self._runner = runner

    @property
    def free_tier_confirmed(self) -> bool:
        """The ledger's name for "the operator asserted that calls cost nothing extra", unless the CLI contradicted it."""
        return self.usage_credits_off and not self.paid_usage_reported

    @property
    def calls_left(self) -> int:
        return max(0, self.max_calls - self.requests_sent)

    @property
    def generation_config(self) -> dict:
        return {"effort": self._params["effort"], "max_output_tokens": self._params["max_output_tokens"],
                "cli_version": self.cli_version}

    def _env(self) -> dict:
        env = {k: os.environ[k] for k in ENV_PASSED if k in os.environ}
        env.update({
            "PATH": os.pathsep.join(filter(None, [os.path.dirname(self._executable or ""), "/usr/bin", "/bin"])),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            # Prompts hold third-party source text: "@file" must not load a file, nor a keyword add an instruction.
            "CLAUDE_CODE_DISABLE_ATTACHMENTS": "1",
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(self._params["max_output_tokens"]),
            "CLAUDE_CODE_MAX_RETRIES": str(self.config["limits"]["max_transport_retries_per_call"]),
        })
        return env

    def _ask_cli(self, *args) -> str:
        for left in reversed(range(LOCAL_TRIES)):
            try:
                with tempfile.TemporaryDirectory(prefix="molt-claude-") as cwd:
                    text = self._runner([self._executable, *args], b"", self._env(), cwd, 30)[1].decode("utf-8", "replace")
                if text.strip() or not left:
                    return text
            except (OSError, subprocess.SubprocessError) as exc:
                if not left:
                    raise ClientBlocked(f"Claude Code could not be started: {type(exc).__name__}") from exc
            time.sleep(LOCAL_WAIT_S)

    def _check_same_version(self, known: Optional[str]) -> None:
        """Between separate processes the installed CLI may have been updated."""
        if known and ".".join(map(str, parse_version(self._ask_cli("--version")))) != known:
            raise ClientBlocked(f"Claude Code is no longer version {known}; runs with different versions are not pooled")

    def check_gates(self) -> None:
        if os.environ.get("MOLT_NO_NETWORK"):
            raise ClientBlocked("MOLT_NO_NETWORK is set; refusing to contact the model")
        if not self.usage_credits_off:
            raise ClientBlocked("live calls require the operator to confirm that usage credits are off in the Claude "
                                "account; past the plan limit they cost money")
        self._check_limit_notice()
        if self.requests_sent >= self.max_calls:
            raise ClientBlocked(f"the configured ceiling of {self.max_calls} calls is reached")
        if not self._executable:
            raise ClientBlocked("the claude command was not found")
        if self.cli_version is None:
            text = self._ask_cli("--version")
            found, needed = parse_version(text), parse_version(self.config["min_cli_version"])
            if not found or found < needed:
                raise ClientBlocked(f"Claude Code {text.strip()[:40] or 'of unknown version'} is too old for "
                                    f"{self.model_requested}; {self.config['min_cli_version']} or later is needed")
            self.cli_version = ".".join(map(str, found))
        try:
            status = _dict(json.loads(self._ask_cli("auth", "status", "--json")))
        except ValueError:
            status = {}
        # Only the method is reported: the status also contains account details.
        if status.get("loggedIn") is not True or status.get("authMethod") != "claude.ai" \
                or status.get("apiProvider") != "firstParty":
            raise ClientBlocked("Claude Code is not signed in with a claude.ai subscription "
                                f"(method: {_text(status.get('authMethod')) or 'unknown'})")

    def _check_limit_notice(self) -> None:
        if self.limit_notice:
            raise ClientBlocked(f"paused to stay inside the Claude plan: {self.limit_notice}")

    def command(self, system: str) -> list:
        return [self._executable, "-p", "--model", self.model_requested, "--effort", self._params["effort"],
                "--system-prompt", system, "--tools", "", "--max-turns", "1", "--safe-mode", "--restricted",
                "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence",
                "--output-format", "stream-json", "--verbose"]

    def generate(self, system: str, turns: list, *, purpose: str) -> dict:
        prompt = build_prompt(turns)
        known = self.cli_version
        self.check_gates()
        self._check_same_version(known)
        self.requests_sent += 1
        error, stderr = None, b""
        start = time.perf_counter()
        with tempfile.TemporaryDirectory(prefix="molt-claude-") as cwd:
            try:
                code, stdout, stderr = self._runner(self.command(system), prompt.encode("utf-8"), self._env(), cwd,
                                                    self.config["limits"]["call_timeout_seconds"])
                if code:
                    error = f"the CLI exited with status {code}"
            except subprocess.TimeoutExpired as exc:
                stdout, error = exc.stdout or b"", f"no answer within {exc.timeout} s"
            except OSError as exc:
                stdout, error = b"", f"the CLI could not be started: {type(exc).__name__}"
        latency_ms = round((time.perf_counter() - start) * 1000, 2)
        events, note = parse_events(stdout), None
        result = next((e for e in events if e.get("type") == "result"), None)
        if error and result and result.get("is_error") is False and any(e.get("type") == "assistant" for e in events):
            error, note = None, error  # the answer was complete; only the end of the process went wrong
        out = self._read(events, error, stderr, latency_ms)
        out["raw_response"]["process_note"] = note
        return out

    def _note_limits(self, events: list) -> None:
        for event in events:
            if event.get("type") != "rate_limit_event":
                continue
            info = _dict(event.get("rate_limit_info"))
            if info.get("isUsingOverage") not in (None, False):
                self.paid_usage_reported = True
                self.limit_notice = "the CLI reports that usage credits are being used"
            elif info.get("status") != "allowed":
                self.limit_notice = f"limit status {info.get('status')!r}, resets at {info.get('resetsAt')}"

    def _read(self, events: list, error: Optional[str], stderr: bytes, latency_ms: float) -> dict:
        def of(kind, subtype=None):
            return [e for e in events if e.get("type") == kind and subtype in (None, e.get("subtype"))]

        result = (of("result") or [{}])[-1]
        init = (of("system", "init") or [{}])[0]
        replies = [e for e in of("assistant") if not e.get("is_api_error_message")]
        messages = [_dict(e.get("message")) for e in replies]
        self._note_limits(events)
        kind = next((_text(e.get("error")) for e in of("assistant") if e.get("error")), None)
        http = _count(result.get("api_error_status"))
        # The model answered, but with nothing usable. That is its outcome, not a failed request (ceilings.json).
        refused, too_long = result.get("stop_reason") == "refusal", kind == "max_output_tokens"
        empty = not messages and not result.get("is_error") and bool(_count(result.get("num_turns")))
        if not result:
            error = error or "the CLI returned no result"
        elif refused or too_long:
            error = kind = None
        elif result.get("is_error"):
            error = f"{kind or result.get('subtype')}: {_text(result.get('result')) or ''}"[:500]
        if kind == "rate_limit" or http == 429:
            http = 429
            self.limit_notice = self.limit_notice or "a call was refused by a usage limit"
        if kind == "billing_error" or http == 402:
            self.limit_notice = self.limit_notice or "a call was refused for a billing reason"
        permanent = kind in PERMANENT_ERRORS or http in PERMANENT_HTTP

        models = sorted({m["model"] for m in messages if _text(m.get("model"))})
        if not error and not messages and not (refused or empty):
            error = "the CLI returned no model reply"
        if not error and messages and models != [self.model_requested]:
            error, permanent = f"answered by {models}, not by the pinned {self.model_requested}", True
        if not error and (init.get("apiKeySource") != "none" or _list(init.get("tools")) or _list(init.get("mcp_servers"))):
            error, permanent = "the CLI did not run as configured (API key, tools or MCP servers were present)", True

        attempts = [{"attempt": i, "http_status": _count(e.get("error_status")), "latency_ms": None,
                     "error": _text(e.get("error")) or "retried by the CLI"} for i, e in enumerate(of("system", "api_retry"), 1)]
        attempts.append({"attempt": len(attempts) + 1, "http_status": http if error else 200, "latency_ms": latency_ms,
                         "error": error})
        stops = {_text(m.get("stop_reason")) for m in messages} | {_text(result.get("stop_reason"))}
        # Without tools a second model message only occurs when the CLI continues a reply that hit the output limit.
        cut = too_long or "max_tokens" in stops or len({m.get("id") for m in messages}) > 1
        return _result(
            source=self.source, attempts=attempts, latency_ms=latency_ms, error=error, permanent_error=permanent,
            text="".join(_text(b.get("text")) or "" for m in messages for b in map(_dict, _list(m.get("content")))
                         if b.get("type") == "text"),
            finish_reason="max_tokens" if cut else _text(result.get("stop_reason")), truncated=cut,
            blocked="refusal" in stops, model_version=models[0] if len(models) == 1 else None,
            response_id=_text(messages[-1].get("id")) if messages else None, usage=_usage(result),
            raw_response={
                "init": {k: init.get(k) for k in INIT_FIELDS},
                "messages": messages,
                "rate_limits": [e.get("rate_limit_info") for e in of("rate_limit_event")],
                "result": {k: result.get(k) for k in ("subtype", "is_error", "stop_reason", "num_turns", "usage",
                                                      "modelUsage", "duration_api_ms", "api_error_status")},
                # Retries, continuations and repeated questions happen inside the CLI, so one call can be several requests.
                "attempts": attempts, "api_requests": len(attempts) + max(0, (_count(result.get("num_turns")) or 1) - 1),
                "list_price_equivalent_usd": result.get("total_cost_usd"),
                "stderr": stderr.decode("utf-8", "replace").replace(os.path.expanduser("~"), "~")[:2000] if error else "",
            })
