"""Validate manifests without indexing anything.

A manifest is the one input that changes how the graph is *assembled* rather than what
goes into it. A repository that fails to parse is missing from the index and says so; a
repository whose manifest is internally inconsistent produces a graph that is wrong and
silent about it. Declared deployments make that sharper: with no default deployment, every
edge whose caller names no deployment in particular has no defined owner.

So manifests are checked up front, all of them, before the first repository is indexed, and
a failure stops the run. Reading a handful of small files costs a second; finding the same
mistake partway through a fleet sweep costs the sweep.

The same pass is exposed as `mind1 check`, so a service repository can validate its own
manifest in its own CI and learn it is broken when it is edited rather than when somebody
else's nightly sweep behaves oddly.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .manifest import ManifestError, find_manifest, load_manifest

ERROR, WARNING = "error", "warning"


@dataclass
class Problem:
    repo: str      #: directory name, as a sweep reports it
    message: str
    level: str = ERROR
    manifest: str = ""   #: manifest file name, where one was found

    def render(self) -> str:
        where = f"{self.repo}/{self.manifest}" if self.manifest else self.repo
        return f"{where}: {self.message}"


def _declared_paths(manifest) -> list[tuple[str, str]]:
    """(kind, path) for every sub-path the manifest points at."""
    out = [("service", s.path) for s in manifest.services]
    out += [("library", p) for p in manifest.library_paths]
    out += [("guidance", p) for p in manifest.guidance_paths]
    return out


def check_repo(repo: Path) -> list[Problem]:
    """Every problem in one repository's manifest. Empty means it is usable.

    A repository with no manifest is not a problem: no manifest is the zero-config default,
    one service named after the folder.
    """
    repo = Path(repo)
    name = repo.name
    found = find_manifest(repo)
    if found is None:
        return []
    try:
        manifest = load_manifest(repo)
    except ManifestError as exc:
        # The manifest errors name the file themselves, which reads twice over once the
        # repository is named as well.
        message = str(exc)
        prefix = f"{found.name}: "
        return [Problem(name, message[len(prefix):] if message.startswith(prefix)
                        else message, ERROR, found.name)]
    except Exception as exc:  # noqa: BLE001 - a YAML or JSON syntax error, reported as one
        return [Problem(name, f"{found.name} could not be read: {exc}", ERROR, found.name)]
    if manifest is None:  # pragma: no cover - find_manifest already said there is one
        return []

    problems: list[Problem] = []
    for kind, raw in _declared_paths(manifest):
        rel = (raw or ".").strip("/")
        target = repo if rel in ("", ".") else repo / rel
        # A path that climbs out of the repository would have the indexer read, and the
        # store record as this repository's, code that belongs to another one.
        try:
            target.resolve().relative_to(repo.resolve())
        except ValueError:
            problems.append(Problem(
                name, f"{kind} path '{raw}' points outside the repository", ERROR,
                found.name))
            continue
        if not target.is_dir():
            problems.append(Problem(
                name, f"{kind} path '{raw}' does not exist", ERROR, found.name))
    return problems


def check_tree(base: Path) -> tuple[int, list[Problem]]:
    """(repositories looked at, problems) for every repository directly under `base`."""
    from .indexing import _looks_like_repo

    base = Path(base)
    repos = sorted(d for d in base.iterdir() if _looks_like_repo(d))
    problems = [p for repo in repos for p in check_repo(repo)]
    return len(repos), problems


def preflight(paths: list[Path], out) -> bool:
    """Check before indexing. True to go ahead, False to stop, having said why.

    Every problem is reported, not the first: a fleet with three broken manifests should
    take one run to find out, not three.
    """
    problems = [p for path in paths for p in check_repo(path)]
    errors = [p for p in problems if p.level == ERROR]
    for p in problems:
        print(f"  {p.render()}", file=out)
    if not errors:
        return True
    print(f"\nNothing was indexed. {len(errors)} manifest error(s) must be fixed first; "
          f"`mind1 check <repo>` reports them on their own, and --skip-manifest-check "
          f"indexes anyway.", file=out)
    return False
