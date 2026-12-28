# Maintaining prometheux-mcp

This file is not shipped with the package: `README.md` is the PyPI page, so
release steps live here instead.

## Releasing a New Version

Merging a version bump into `main` publishes to PyPI — see
`.github/workflows/publish.yml`. Nothing is built from a laptop, so what customers
install is always a commit that was reviewed.

```bash
# 1. Bump the version. This is the only place it lives: setup.py stamps it into
#    the package metadata, and prometheux_mcp.__version__ reads it back out.
echo "0.1.13" > version.txt

# 2. Open a PR with that change and merge it. That is the whole release.
```

The guard job compares `version.txt` against the tags that already exist, so a
merge that does not bump the version is a no-op. A merge that does bump it runs the
tests, builds, publishes, attests the artifacts, tags the commit `v0.1.13`, and
opens a GitHub Release with the SBOM and checksums attached. A version already on
PyPI fails the upload rather than being skipped quietly.

Do not push a `v*` tag by hand. Nothing listens for tags: the tag is written after
a successful upload as the record of what shipped, and it is what the guard reads
to decide whether the next merge is a release.

> **One-time PyPI setup.** The workflow authenticates with [trusted
> publishing](https://docs.pypi.org/trusted-publishers/) rather than a stored API
> token, so it must be registered once on PyPI: project `prometheux-mcp` →
> Publishing → add a GitHub publisher with owner `prometheuxresearch`, repository
> `px-mcp-server`, workflow `publish.yml`, environment `pypi`.
>
> The environment name is not optional. A trusted publisher is bound to the
> workflow filename rather than to any branch, so without it a branch carrying a
> modified `publish.yml` can mint a real publishing token. Naming `pypi` on both
> sides — and restricting that environment to `main` under Settings →
> Environments → `pypi` → deployment branch policy — is what ties a release to a
> reviewed commit. The environment has to exist before the workflow runs, or the
> publish job fails with `Missing environment 'pypi'`.

> **Pin the MCP SDK deliberately.** `install_requires` caps `mcp` below 2.0,
> because the 2.x SDK removed the low-level decorators this server is built on.
> An uncapped release resolves to 2.x on a user's fresh install and fails on
> import — silently, since it breaks on their machine and not ours. Lift the cap
> only together with a port to the 2.x server API.

Users get the new version when they run the installation script or
`pipx upgrade prometheux-mcp`.
