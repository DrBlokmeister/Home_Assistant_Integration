# OpenEPaperLink fork

Keep the Apache license, upstream attribution and integration domain. Follow upstream style and the checks in [README.md](README.md). Work in a topic worktree. Keep production credentials, AP addresses, registry dumps and physical tag data out of source, tests and logs.

- Use the locked minimum HA environment and the second Core version in the [release matrix](.github/workflows/upstream-release.yml). Check the effective version after installing the second environment with `uv --no-config pip`. A regular uv sync restores the minimum.
- Preserve the original config entry, registry rows and existing service calls. Keep the current radio separate from content ownership and from the registry entry. All tag writes go through `Mesh.target`. Test stale and conflicting reports, roaming, disconnects, retry limits, migration and unload using synthetic clients.
- Run the full suite including the Git fixture tests before release. Check the installed ZIP in an isolated environment. Never test a release by deploying to a real HA instance or sending a command to a physical tag.
- Review [release safeguards](scripts/README.md) before changing sync logic. Do not execute candidate code in a job with publication credentials. Resolve blocked releases in a reviewed change that retains custom behavior and advances the upstream pin. Never force-push or overwrite a published version.
