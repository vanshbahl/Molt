"""Container verification harness (ROADMAP Phase 4). See DOCS/VERIFICATION.md."""

from .environment import BackendError, DockerBackend, FakeBackend, Limits
from .manifest import Manifest, ManifestError, load_manifest, load_manifest_dict, parse_manifest
from .policy import PolicyResult, Violation, evaluate_policy, parse_patch, patch_digest
from .runner import GitSource, SourceError, Verifier, differing_fields, reproduce

__all__ = [
    "BackendError", "DockerBackend", "FakeBackend", "GitSource", "Limits", "Manifest", "ManifestError", "PolicyResult",
    "SourceError", "Verifier", "Violation", "differing_fields", "evaluate_policy", "load_manifest",
    "load_manifest_dict", "parse_manifest", "parse_patch", "patch_digest", "reproduce",
]
