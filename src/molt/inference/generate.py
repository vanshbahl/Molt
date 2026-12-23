"""Request, retain, parse and validate exactly one rule proposal.

The response is never repaired. The only normalisation is removing a single
Markdown code fence around the whole response, as the pilot runner does; it is
recorded in ``fence_stripped``. Duplicate object keys, NaN/Infinity and unpaired
surrogates are rejected as malformed JSON: parsers disagree about their meaning.
So is nesting beyond ``MAX_JSON_DEPTH``, which could not be written to a record.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import secrets
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional, Union

from ..models import SCHEMA_VERSION, WITH_V3_OPERATIONS
from ..schema import Issue, parse_rule, rule_sha256, semantic_errors, structural_errors
from .client import LIVE, MAX_JSON_DEPTH, NoRequestMade, nested_deeper_than
from .evidence import sha256_text
from .prompts import prompt_hashes
from .usage import FREE_TIER_BASIS, UsageLedger, make_entry

PROPOSAL_SCHEMA = "molt.proposal.v1"
RAW_SCHEMA = "molt.raw_response.v1"

VALID = "valid"
MALFORMED_JSON = "malformed_json"
TRUNCATED = "truncated"
REFUSED = "refused"
SCHEMA_INVALID = "schema_invalid"
SEMANTIC_INVALID = "semantic_invalid"
TRANSPORT_FAILURE = "transport_failure"
OUTCOMES = (VALID, MALFORMED_JSON, TRUNCATED, REFUSED, SCHEMA_INVALID, SEMANTIC_INVALID, TRANSPORT_FAILURE)

V3_OPS = {"move_flag_into_dict", "remove_result_method"}
KNOWN_OPS = {"rename_symbol", "change_import", "rename_argument", "add_argument", "remove_argument",
             "replace_call", "abstain"}
_FENCED = re.compile(r"\A```[A-Za-z0-9_-]*[ \t]*\r?\n(.*?)\r?\n?```\Z", re.DOTALL)


@dataclass(frozen=True)
class Classification:
    outcome: str
    rule: Optional[dict] = None
    rule_sha256: Optional[str] = None
    issues: tuple = ()
    codes: tuple = ()
    fence_stripped: bool = False


@dataclass(frozen=True)
class Proposal:
    proposal_id: str
    started_at: str
    purpose: str
    context: dict
    outcome: str
    rule: Optional[dict]
    rule_sha256: Optional[str]
    issues: list
    codes: list
    fence_stripped: bool
    response_text: str
    response_sha256: str
    finish_reason: Optional[str]
    usage: dict
    attempts: list
    api_requests: Optional[int]  # with continuations and repeats inside the client, where they are reported
    latency_ms: Optional[float]
    model_requested: Optional[str]
    model_version: Optional[str]
    source: str
    error: Optional[str]
    permanent_error: bool
    prompt: dict
    raw_path: Optional[str]

    @property
    def valid(self) -> bool:
        return self.outcome == VALID

    @property
    def consumed(self) -> bool:
        """Any model output uses a proposal. A transport failure produced no output."""
        return self.outcome != TRANSPORT_FAILURE

    def to_dict(self) -> dict:
        return {"schema": PROPOSAL_SCHEMA, **asdict(self)}


# --------------------------------------------------------------------------
# Parsing and classification
# --------------------------------------------------------------------------


def _no_duplicates(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate object key {key!r}")
        out[key] = value
    return out


def _no_constant(name):
    raise ValueError(f"non-standard JSON constant {name}")


def parse_json_strict(text: str) -> tuple:
    """Return (data, fence_stripped). Raises ValueError on anything but one JSON document."""
    stripped = text.strip()
    fenced = _FENCED.match(stripped)
    if fenced:
        stripped = fenced.group(1)
    try:
        data = json.loads(stripped, object_pairs_hook=_no_duplicates, parse_constant=_no_constant)
        if nested_deeper_than(data, MAX_JSON_DEPTH):
            raise ValueError(f"JSON nests more than {MAX_JSON_DEPTH} levels")
        json.dumps(data, ensure_ascii=False).encode("utf-8")  # unpaired surrogates cannot be hashed or written
    except RecursionError as exc:
        raise ValueError("JSON is nested too deeply") from exc
    return data, bool(fenced)


def _structural_codes(data, schema_version: str) -> list:
    """Name the failure kinds the roadmap asks to track separately."""
    if not isinstance(data, dict):
        return ["not_an_object"]
    codes = []
    if data.get("schema_version") != schema_version:
        codes.append("unsupported_schema_version")
    ops = data.get("operations")
    for op in ops if isinstance(ops, list) else []:
        name = op.get("op") if isinstance(op, dict) else None
        if not isinstance(name, str) or name not in KNOWN_OPS | (V3_OPS if schema_version in WITH_V3_OPERATIONS else set()):
            codes.append("unknown_operation")
            break
    return codes or ["schema_violation"]


def classify_response(response: dict, schema_version: str = SCHEMA_VERSION) -> Classification:
    """Classify one client result against the rule version that was asked for. Order matters: a blocked or cut-off response is never parsed."""
    if response.get("error"):
        code = "permanent_error" if response.get("permanent_error") else "transient_error"
        return Classification(TRANSPORT_FAILURE, issues=(str(response["error"]),), codes=(code,))
    finish = response.get("finish_reason")
    if response.get("blocked"):
        return Classification(REFUSED, issues=(f"the provider blocked the response (finish reason {finish})",),
                              codes=("provider_block",))
    if response.get("truncated"):
        return Classification(TRUNCATED, issues=("the output limit was reached before the response ended",),
                              codes=("output_limit",))
    text = response.get("text") or ""
    if not text.strip():
        return Classification(MALFORMED_JSON, issues=(f"empty response (finish reason {finish})",),
                              codes=("empty_response",))
    try:
        data, fenced = parse_json_strict(text)
    except ValueError as exc:
        return Classification(MALFORMED_JSON, issues=(f"invalid JSON: {exc}",), codes=("invalid_json",))

    issues = structural_errors(data, schema_version) if isinstance(data, dict) else [Issue("$", "rule must be a JSON object")]
    digest = rule_sha256(data) if isinstance(data, dict) else None
    if issues:
        return Classification(SCHEMA_INVALID, data if isinstance(data, dict) else None, digest,
                              tuple(map(str, issues)), tuple(_structural_codes(data, schema_version)), fenced)
    issues = semantic_errors(data)
    if issues:
        return Classification(SEMANTIC_INVALID, data, digest, tuple(map(str, issues)), ("semantic_violation",), fenced)
    return Classification(VALID, data, parse_rule(data).sha256, fence_stripped=fenced)


# --------------------------------------------------------------------------
# One proposal
# --------------------------------------------------------------------------


def write_immutable_json(path: Path, record: dict) -> Path:
    """Create a read-only file; an existing file is never overwritten."""
    text = json.dumps(record, indent=2) + "\n"  # before the file exists, so a failure leaves no partial file
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "x", encoding="utf-8") as f:
        f.write(text)
    os.chmod(path, 0o444)
    return path


def _check_retention(ledger: UsageLedger, raw_dir: Path) -> None:
    """Refuse to send a request whose outcome could not be recorded."""
    try:
        raw_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=raw_dir):
            pass
        ledger.check_writable()
    except OSError as exc:
        raise NoRequestMade(f"the response could not be retained, so no request was made: {exc}") from exc


def propose(client, system: str, turns: list, *, purpose: str, context: Optional[dict] = None,
            ledger: Optional[UsageLedger] = None, raw_dir: Union[str, Path, None] = None,
            schema_version: str = SCHEMA_VERSION) -> Proposal:
    """Make one model request and return its classified, retained result.

    The raw response is written before it is parsed. A live client needs both a
    ledger and a raw directory, both writable, because every real attempt must be
    retained. ``NoRequestMade`` propagates: nothing was sent or consumed.
    """
    source = getattr(client, "source", "unspecified")
    if source == LIVE and (ledger is None or raw_dir is None):
        raise ValueError("live proposals need a usage ledger and a raw response directory")
    if source == LIVE:
        _check_retention(ledger, Path(raw_dir))
    now = datetime.datetime.now(datetime.timezone.utc)
    proposal_id = now.strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(4)
    context = dict(context or {})
    prompt = prompt_hashes(system, turns)

    response = client.generate(system, turns, purpose=purpose)
    source = response.get("source", source)

    raw_path = None
    outcome = "not_classified"  # only recorded if saving or classifying the response raises
    try:
        if raw_dir is not None:
            raw_path = write_immutable_json(Path(raw_dir) / f"response_{proposal_id}.json", {
                "schema": RAW_SCHEMA, "proposal_id": proposal_id, "purpose": purpose, "context": context,
                "prompt": prompt, "system": system, "turns": turns, "response": response})
        result = classify_response(response, schema_version)
        outcome = result.outcome
    finally:
        if ledger is not None:
            ledger.append(make_entry(
                response, purpose=purpose, outcome=outcome, model_requested=getattr(client, "model_requested", None),
                free_tier_confirmed=getattr(client, "free_tier_confirmed", False) is True,
                zero_cost_basis=getattr(client, "zero_cost_basis", FREE_TIER_BASIS),
                context={**context, "proposal_id": proposal_id, "prompt_sha256": prompt["prompt_sha256"]}))

    text = response.get("text") or ""
    return Proposal(
        proposal_id=proposal_id, started_at=now.isoformat(), purpose=purpose, context=context, outcome=result.outcome,
        rule=result.rule, rule_sha256=result.rule_sha256, issues=list(result.issues), codes=list(result.codes),
        fence_stripped=result.fence_stripped, response_text=text, response_sha256=sha256_text(text),
        finish_reason=response.get("finish_reason"), usage=dict(response.get("usage") or {}),
        attempts=list(response.get("attempts") or []),
        api_requests=(response.get("raw_response") or {}).get("api_requests"), latency_ms=response.get("latency_ms"),
        model_requested=getattr(client, "model_requested", None), model_version=response.get("model_version"),
        source=source, error=response.get("error"), permanent_error=bool(response.get("permanent_error")),
        prompt=prompt, raw_path=str(raw_path) if raw_path else None)
