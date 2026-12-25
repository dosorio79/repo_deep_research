# Container supply-chain security (v1.0)

- Use immutable OCI manifest digests after checking the registry, not guessed hashes. Exact tags alone are not immutable.
- External downloads must have a pinned version and trusted committed SHA-256 digests for supported architectures. Verify before extraction or execution.
- Install Python dependencies from the committed lockfile; preserve runtime-only dependency boundaries. Do not silently regenerate lockfiles or introduce unrelated upgrades.
- Keep existing image checks and validate changed images before deployment. Avoid application releases for CI-only maintenance.

## uv

Version 0.11.19 is verified against the architecture-specific [official release archive digests](https://github.com/astral-sh/uv/releases/tag/0.11.19). OCI base image digests still require registry verification.
