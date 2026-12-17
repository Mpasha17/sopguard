# Releasing

1. Update `__version__` in `src/sopguard/__init__.py` and move the `[Unreleased]` notes in `CHANGELOG.md` under
   the new version.
2. Commit, then tag and push: `git tag v0.2.0 && git push origin v0.2.0`.

The `release` workflow then:

* checks that the tag matches the package version, builds the sdist and wheel, and runs `twine check`;
* creates a GitHub release with the changelog section and the built files;
* builds the Docker image and pushes `ghcr.io/mpasha17/sopguard:<version>` and `:latest` (uses the
  workflow's own `GITHUB_TOKEN`; make the package public under the repo's Packages settings once);
* publishes to PyPI **only if** the repository variable `PYPI_PUBLISH` is `true`.

## One-time PyPI setup (trusted publishing, no token stored)

1. On pypi.org, create the project's trusted publisher: Account, Publishing, "Add a new pending publisher" with
   owner `Mpasha17`, repository `sopguard`, workflow `release.yml`, environment `pypi`.
2. In the GitHub repo: Settings, Environments, create `pypi` (optionally require a reviewer).
3. Settings, Secrets and variables, Actions, Variables: add `PYPI_PUBLISH` = `true`.

Until then, users install from git: `pip install "sopguard @ git+https://github.com/Mpasha17/sopguard"`.
