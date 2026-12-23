"""One conversation at a time with the pinned Claude model, for the tool loop of arms A and B.

``ClaudeCodeClient`` starts a new CLI process per call and can send user turns
only. Here one ``claude -p`` process stays open for one conversation, so the
model's earlier replies stay in place and the provider can cache the growing
prefix, as it does for ordinary use of the CLI. A second process that is given
the old turns cannot do the same: the CLI answers or reorders them.

``generate`` still receives the whole conversation. One user turn alone starts
a new conversation in a new process and an empty directory. Longer input must
repeat the open conversation exactly and add one user turn; anything else is
refused, because the CLI cannot forget or change what it was already told.

All gates of ``ClaudeCodeClient`` are checked before every message. Any error
ends the conversation. So does a refused message, because the CLI then removes
it from the history; the result says ``conversation_open: False``.
"""

from __future__ import annotations

import json
import queue
import subprocess
import tempfile
import threading
import time
from typing import Callable, Optional

from .claude_code import ClaudeCodeClient, parse_events, parse_version
from .client import EMPTY_REPLY, ClientBlocked, encodable

CLOSE_WAIT_S = 5


def is_result(line: bytes) -> bool:
    """Whether a stream-json line is the event that ends an answer."""
    return any(event.get("type") == "result" for event in parse_events(line))


def user_message(text: str) -> bytes:
    """One input line. ``client_composed`` asks the CLI to deliver the text as written."""
    return (json.dumps({"type": "user", "client_composed": True, "parent_tool_use_id": None,
                        "message": {"role": "user", "content": [{"type": "text", "text": text}]}}) + "\n").encode("ascii")


class CliProcess:
    """A running CLI. Threads do the blocking reads and writes, so that a timeout always holds."""

    def __init__(self, argv: list, env: dict, cwd: str):
        self._stderr = tempfile.TemporaryFile()
        try:
            self._process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._stderr, env=env, cwd=cwd)
        except OSError:
            self._stderr.close()
            raise
        self._idle = True  # nothing is being answered
        self._lines = queue.Queue()  # output lines, then None at the end of the output
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        for line in self._process.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def _write(self, data: bytes) -> None:
        try:
            self._process.stdin.write(data)
            self._process.stdin.flush()
        except (OSError, ValueError):
            pass  # the process is gone; the reader reports the end of the output

    def ask(self, data: bytes, timeout: float) -> bytes:
        """Send one line and return the output up to the next result, or up to the end if the CLI stops.

        Raises ``subprocess.TimeoutExpired`` with the partial output.
        """
        self._idle = False
        threading.Thread(target=self._write, args=(data,), daemon=True).start()
        deadline, out = time.monotonic() + timeout, []
        while True:
            try:
                line = self._lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                raise subprocess.TimeoutExpired("claude", timeout, b"".join(out)) from None
            if line is None:
                self._lines.put(None)
                return b"".join(out)
            out.append(line)
            if is_result(line):
                self._idle = True
                return b"".join(out)

    def unread(self) -> bytes:
        """Output that arrived after the last result."""
        out = []
        while True:
            try:
                line = self._lines.get_nowait()
            except queue.Empty:
                return b"".join(out)
            if line is None:
                self._lines.put(None)
                return b"".join(out)
            out.append(line)

    def stderr(self) -> bytes:
        self._stderr.seek(0)
        return self._stderr.read()

    def close(self) -> None:
        """Stop the process. ``unread`` still returns what it wrote before it ended."""
        if self._idle:  # let it finish by itself, so that a late warning is not cut off
            try:
                self._process.stdin.close()
                self._process.wait(CLOSE_WAIT_S)
            except (OSError, subprocess.TimeoutExpired):
                pass
        self._process.terminate()
        try:
            self._process.wait(CLOSE_WAIT_S)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()
        self._reader.join(CLOSE_WAIT_S)
        output = [] if self._reader.is_alive() else [self._process.stdout]  # closing it would wait for the reader
        for stream in (self._process.stdin, *output, self._stderr):
            try:
                stream.close()
            except OSError:
                pass  # unsent input of a process that is gone


class _Conversation:
    def __init__(self, system: str, start: Callable):
        self.system, self.turns, self.list_price = system, [], 0.0
        self._directory = tempfile.TemporaryDirectory(prefix="molt-claude-")
        try:
            self.process = start(self._directory.name)
        except OSError:
            self._directory.cleanup()
            raise

    def close(self) -> bytes:
        """End the process and return its unread output."""
        try:
            self.process.close()
            return self.process.unread()
        finally:
            self._directory.cleanup()


class ClaudeConversationClient(ClaudeCodeClient):
    append_only = True  # callers must not shorten or edit earlier turns

    def __init__(self, config: dict, *, spawn: Callable = CliProcess, **kwargs):
        super().__init__(config, **kwargs)
        self._spawn = spawn
        self._conversation = None

    def _env(self) -> dict:
        return {**super()._env(), "DISABLE_AUTO_COMPACT": "1"}  # a summary would replace turns the caller believes were sent

    def command(self, system: str) -> list:
        return [*super().command(system), "--input-format", "stream-json"]

    def close(self) -> None:
        """End the open conversation, if any. A plan warning after its last answer still stops the next one."""
        conversation, self._conversation = self._conversation, None
        if conversation is not None:
            self._note_limits(parse_events(conversation.close()))

    def generate(self, system: str, turns: list, *, purpose: str) -> dict:
        self._check_turns(system, turns)
        if len(turns) == 1:
            self.close()
            known = self.cli_version
            self.check_gates()
            if known and ".".join(map(str, parse_version(self._ask_cli("--version")))) != known:
                raise ClientBlocked(f"Claude Code is no longer version {known}; runs with different versions are not pooled")
        else:
            self.check_gates()
            # Read late output last: the gates take a moment, and a warning can follow the answer it belongs to.
            late = parse_events(self._conversation.process.unread())
            self._note_limits(late)
            if any(e.get("type") in ("assistant", "result") for e in late):
                self.close()
                return self._read([], "the CLI produced an answer that was not asked for", b"", 0.0)
            self._check_limit_notice()
        self.requests_sent += 1
        error, stdout, stderr = None, b"", b""
        start = time.perf_counter()
        try:
            if self._conversation is None:
                self._conversation = _Conversation(system, lambda cwd: self._spawn(self.command(system), self._env(), cwd))
            stdout = self._conversation.process.ask(user_message(turns[-1]["text"]), self.config["limits"]["call_timeout_seconds"])
        except subprocess.TimeoutExpired as exc:
            stdout, error = exc.stdout or b"", f"no answer within {exc.timeout} s"
        except OSError as exc:
            error = f"the CLI could not be started: {type(exc).__name__}"
        latency_ms = round((time.perf_counter() - start) * 1000, 2)
        events = parse_events(stdout)
        if any(e.get("type") == "system" and e.get("subtype") == "compact_boundary" for e in events):
            error = error or "the CLI replaced earlier turns with a summary"
        if self._conversation is not None:
            stderr = self._conversation.process.stderr()
        result = self._read(events, error, stderr, latency_ms)
        if self._conversation is not None:
            self._per_message_price(result["raw_response"])
        if result["error"] or result["blocked"]:
            self.close()
            return {**result, "conversation_open": False}
        self._conversation.turns = [*map(dict, turns), {"role": "model", "text": encodable(result["text"]) or EMPTY_REPLY}]
        return result

    def _check_turns(self, system: str, turns: list) -> None:
        if not turns or turns[-1]["role"] != "user" or not turns[-1]["text"].strip():
            raise ValueError("the last turn must be a user turn with text")
        if len(turns) == 1:
            return
        current = self._conversation
        if current is None or current.system != system or turns[:-1] != current.turns:
            raise ValueError("these turns do not continue the open conversation; earlier turns cannot be changed or replayed")

    def _per_message_price(self, raw: dict) -> None:
        """The CLI reports a running total for the conversation; keep it and add this message's share."""
        total, before = raw["list_price_equivalent_usd"], self._conversation.list_price
        known = isinstance(total, (int, float)) and before is not None
        raw["conversation_list_price_equivalent_usd"] = total
        raw["list_price_equivalent_usd"] = round(total - before, 10) if known else None
        self._conversation.list_price = total if known else None
