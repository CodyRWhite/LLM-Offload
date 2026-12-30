# Contributing

How to run the tests, which branches to use, and how a release is made. Bug reports are welcome in the
[issues](https://github.com/CodyRWhite/llm-offload/issues).

## Development

```bash
git clone https://github.com/CodyRWhite/llm-offload.git && cd llm-offload
git switch integration
python -m venv .venv && . .venv/bin/activate
pip install -e '.[test]'
pytest
```

The tests fake the LiteLLM gateway, so they need no network and no GPU.

## Branches and pull requests

```text
feature/* | fix/* | docs/* | chore/* | ci/*  ->  integration  ->  main
```

Work on a topic branch, such as `feature/<topic>`, and open a pull request into `integration`. `main` accepts pull requests
**only from `integration`**.

Every pull request runs **CI**:

- the tests on Python 3.10 to 3.13, against `mcp` 1.x and 2.x,
- a smoke test over stdio,
- a build of the package and the image.

It also runs the **PR checks**:

- The branch flow above is enforced.
- The title must follow [Conventional Commits](https://www.conventionalcommits.org/), for example `feat(router): ...`.
- The dependency review fails on advisories of high severity.
- Into `main`, a warning appears if the package changed without a new version.

## Branch rules

The rules are kept as code in [`.github/rulesets/`](.github/rulesets):

| Rule | What it does |
|---|---|
| `main` | No direct pushes, forced pushes or deletion. Merges need a pull request with all checks green |
| `integration` | No forced pushes or deletion |
| `v*` tags | Cannot be changed |

An admin of the repository applies them with:

```bash
for f in .github/rulesets/*.json; do
  gh api -X POST repos/CodyRWhite/llm-offload/rulesets --input "$f"
done
```

## Releasing

1. On a topic branch, raise the version in `pyproject.toml`, `server.json` (two places; CI fails if they disagree) and
   `offload_mcp/__init__.py`, and in the install commands of [README.md](README.md#install) and
   [docs/install.md](docs/install.md). Merge into `integration`.
2. Tag that `integration` commit and push the tag: `git tag vX.Y.Z && git push origin vX.Y.Z`.
3. Open a pull request from `integration` to `main`, and merge it when the checks are green.

The tag starts [`.github/workflows/release.yml`](.github/workflows/release.yml). It checks that the tag matches both version
files and that the commit is on `integration`, and runs CI again. Then it

- builds the source package and the wheel,
- pushes `ghcr.io/codyrwhite/llm-offload` for amd64 and arm64,
- creates the GitHub release with both files, marked as a pre-release while the version is 0.x.

**GitHub only.** The workflow also has steps for PyPI and the MCP Registry. They stay off as long as the repository variable
`PYPI_ENABLED` is not set: this project is published on GitHub only.
