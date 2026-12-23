"""Keeps every model call and verification of a sweep, so that an interrupted one can go on.

A resumed replicate starts from the beginning and is fed the kept replies and
verification records in order. It reaches the same state without asking the
model again, because prompts and scores follow from those records alone; a
prompt that differs from the kept one stops the sweep. Calls count from the
moment they are sent, so a call that was interrupted uses up the ceiling even
though no reply exists. A reply to a failed request is kept but not reused.
"""

from __future__ import annotations

import datetime
import json
import secrets
import time
from pathlib import Path
from typing import Callable

from ..inference.client import NoRequestMade
from ..inference.evidence import sha256_text
from ..inference.generate import write_immutable_json
from ..inference.prompts import prompt_hashes


class JournalError(RuntimeError):
    """The journal does not allow this run to start or go on."""


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class SweepJournal:
    def __init__(self, directory: Path, identity: dict, *, resume: bool):
        self.directory = Path(directory)
        head = self.directory / "run.json"
        if head.exists() != resume:
            raise JournalError("a sweep was already started here; go on with --resume" if head.exists() else "there is no sweep to resume here")
        if resume:
            run = _load(head)
            different = sorted(k for k in {*identity, *run["identity"]} if identity.get(k) != run["identity"].get(k))
            if different:
                raise JournalError(f"the sweep was started with another {', '.join(different)}; the parts cannot be pooled")
            self.token = run["token"]
        else:
            self.token = secrets.token_hex(8)
            write_immutable_json(head, {"token": self.token, "identity": identity, "started_at": _now()})

    def _files(self, pattern: str) -> list:
        return sorted((self.directory / "calls").glob(pattern))

    @property
    def calls_started(self) -> int:
        return len(self._files("*.started.json"))

    def summary(self) -> dict:
        replies = [_load(p)["response"] for p in self._files("*.response.json")]
        return {"started": self.calls_started, "answered": sum(not r.get("error") for r in replies),
                "failed": [r["error"] for r in replies if r.get("error")], "interrupted": self.calls_started - len(replies)}


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


class JournalClient:
    """Serves the kept replies of one replicate, then asks ``client``."""

    def __init__(self, client, journal: SweepJournal, replicate: int):
        self._client, self._journal, self._name = client, journal, f"r{replicate}"
        kept = [_load(p) for p in journal._files(f"{self._name}_*.response.json")]
        self._kept = [k for k in kept if not k["response"].get("error")]
        self.replayed = False

    def __getattr__(self, name):
        return getattr(self._client, name)

    def generate(self, system: str, turns: list, *, purpose: str) -> dict:
        prompt = prompt_hashes(system, turns)["prompt_sha256"]
        self.replayed = bool(self._kept)
        if self._kept:
            kept = self._kept.pop(0)
            if kept["prompt_sha256"] != prompt:
                raise JournalError("the prompt differs from the one that was answered before the interruption")
            return kept["response"]
        stem = f"{self._name}_c{len(self._journal._files(f'{self._name}_*.started.json')) + 1:02d}"
        started = write_immutable_json(self._journal.directory / "calls" / f"{stem}.started.json",
                                       {"prompt_sha256": prompt, "purpose": purpose, "at": _now()})
        try:
            response = self._client.generate(system, turns, purpose=purpose)
        except NoRequestMade:
            started.unlink()  # nothing was sent
            raise
        write_immutable_json(started.with_name(f"{stem}.response.json"), {"prompt_sha256": prompt, "response": response})
        return response


class NewCallsLedger:
    """Books each call once: a reply served from the journal was booked when it arrived."""

    def __init__(self, ledger, client: JournalClient):
        self._ledger, self._client = ledger, client

    def check_writable(self) -> None:
        self._ledger.check_writable()

    def append(self, entry: dict) -> dict:
        return entry if self._client.replayed else self._ledger.append(entry)


class JournalVerifier:
    """Keeps the target-version records of one replicate. Baselines always run, because the verifier needs its own."""

    def __init__(self, verify: Callable[..., dict], journal: SweepJournal, replicate: int, *, wait_s: float = 20,
                 sleep: Callable[[float], None] = time.sleep):
        self._verify, self._sleep, self._wait_s = verify, sleep, wait_s
        self._directory = journal.directory / "verifications" / f"r{replicate}"
        self._seen = {}

    def __call__(self, manifest: dict, patch: str, environment: str = "target") -> dict:
        key = sha256_text(json.dumps([manifest, patch], sort_keys=True))[:32]
        path = self._directory / f"{key}_{self._seen.get(key, 0) + 1}.json"
        if environment == "target" and path.exists():
            self._seen[key] = self._seen.get(key, 0) + 1
            return _load(path)
        record = self._verify(manifest, patch, environment=environment)
        if record.get("status") == "infrastructure_error":
            self._sleep(self._wait_s)  # the controller tries again; a restarting Docker needs a moment
        elif environment == "target":
            write_immutable_json(path, record)
            self._seen[key] = self._seen.get(key, 0) + 1
            return _load(path)  # the same types as after a resume
        return record
