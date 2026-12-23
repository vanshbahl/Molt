# Verification containers

Reviewed build recipe for the Phase 4 harness. How the harness uses it, and what the statuses mean: [DOCS/VERIFICATION.md](../DOCS/VERIFICATION.md).

| File | Purpose |
| --- | --- |
| `Dockerfile` | One static recipe for every repository. The base image arrives as `BASE_IMAGE`, pinned by digest; no Dockerfile text is generated. |
| `run_setup.py` | Runs a manifest's image-scoped `setup_commands` as argv lists, without a shell. |

The build context is a tar stream holding these two files plus `requirements.txt` and `setup_commands.json` from the manifest. It never contains repository code, patches or credentials.

## Images

- **Base:** `python:<ver>-slim-bookworm` (Docker official image) only. If the manifest gives `image_digest`, that digest is used. Otherwise the digest of the local or freshly pulled image is recorded in the `image` field of the verification record.
- **Environment image:** `molt-env:<key>`, where the key is the sha256 of base digest, platform, requirements, image-scoped setup commands and the two recipe files. A matching image is reused (`"cache": "warm"`); otherwise it is built (`"cold"`).
- **Wheels:** collected from PyPI, hashed into `/opt/molt/wheels.sha256`, then installed with `--no-index`. Source distributions are allowed, so a build may execute an upstream `setup.py` as root inside the build container.

## Runtime policy

`DockerBackend.run_args` sets this for every container. `tests/test_verification_environment.py` checks the flags.

| Control | Setting |
| --- | --- |
| Network | `--network none`. Only the image build has network access. |
| User | `10001:10001`, `--cap-drop ALL`, `--security-opt no-new-privileges` |
| Filesystem | `--read-only`; size-limited tmpfs at `/work`, `/probe`, `/home/molt`, `/tmp` |
| Host access | No bind mounts, no volumes, no Docker socket. Sources are piped in through `docker exec … tar -x`. |
| Credentials | None passed. Proxy variables that the Docker CLI would inject from its config are blanked. The CLI itself runs with an allowlisted environment. |
| Resources | 2 GiB memory without extra swap, 2 CPUs, 512 processes (defaults; the CLI can change them). tmpfs use counts towards memory. |
| Lifetime | One container per verification, plus a second one for the probe when the manifest has one. Each is killed and removed on every path, and removal is confirmed with `docker ps`. The main process is a bounded `sleep` and the container is started with `--rm`, so it also disappears if the host process dies. |

## Limits of this policy

- Containers reduce exposure to hostile code. They are not a security proof.
- During the build, egress is not filtered by host. pip is pointed at `https://pypi.org/simple`, but image-scoped setup commands and source builds can reach any address.
- Image-scoped setup commands run as root during the build. Review them like code.
- Environment images accumulate. List them with `docker images molt-env`.
