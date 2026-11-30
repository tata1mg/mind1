"""Validating a manifest without indexing, and refusing to index on a bad one.

A manifest error changes how the graph is assembled rather than just omitting a repository
from it, so these pin two things: every problem is reported in one pass, and a run that
finds one writes nothing.
"""
from __future__ import annotations

import json

import pytest
from mind1 import cli
from mind1.check import ERROR, check_repo, check_tree

GOOD_DEPLOYMENTS = {"deployments": [{"name": "routing_api", "default": True},
                                    {"name": "routing_engine"}]}


def _repo(base, name: str, raw: dict | None = None):
    repo = base / name
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "main.py").write_text("def handler():\n    return 1\n")
    if raw is not None:
        (repo / "mind1.json").write_text(json.dumps(raw))
    return repo


# --- what the check finds -------------------------------------------------
def test_a_repo_with_no_manifest_is_fine(tmp_path):
    """No manifest is the zero-config default, not an omission."""
    assert check_repo(_repo(tmp_path, "orders")) == []


def test_a_valid_manifest_is_fine(tmp_path):
    repo = _repo(tmp_path, "routing", GOOD_DEPLOYMENTS)
    assert check_repo(repo) == []


def test_a_manifest_rule_is_reported_rather_than_raised(tmp_path):
    """`load_manifest` raises. A check that propagated that would stop at the first bad
    repository, which is the behaviour this command exists to replace."""
    repo = _repo(tmp_path, "routing", {"deployments": [{"name": "a"}, {"name": "b"}]})
    problems = check_repo(repo)
    assert len(problems) == 1
    assert "default: true" in problems[0].message
    assert problems[0].repo == "routing" and problems[0].manifest == "mind1.json"


def test_unreadable_json_is_reported_as_a_problem_not_a_traceback(tmp_path):
    repo = _repo(tmp_path, "orders")
    (repo / "mind1.json").write_text("{not json")
    problems = check_repo(repo)
    assert len(problems) == 1 and "could not be read" in problems[0].message


@pytest.mark.parametrize("raw, fragment", [
    ({"services": [{"name": "a", "path": "services/a"}]}, "service path 'services/a'"),
    ({"libraries": [{"path": "packages/shared"}]}, "library path 'packages/shared'"),
    ({"guidance": [{"path": "rules"}]}, "guidance path 'rules'"),
])
def test_a_declared_path_that_does_not_exist_is_an_error(tmp_path, raw, fragment):
    """Indexing one of these produces an empty service, which looks like a service with no
    code rather than like a typo."""
    problems = check_repo(_repo(tmp_path, "orders", raw))
    assert [p.message for p in problems] == [f"{fragment} does not exist"]


def test_a_path_climbing_out_of_the_repository_is_an_error(tmp_path):
    """It would file another repository's code under this one's slug."""
    _repo(tmp_path, "neighbour")
    repo = _repo(tmp_path, "orders", {"services": [{"name": "a", "path": "../neighbour"}]})
    problems = check_repo(repo)
    assert len(problems) == 1 and "outside the repository" in problems[0].message


def test_every_problem_is_reported_not_the_first(tmp_path):
    repo = _repo(tmp_path, "orders", {"services": [{"name": "a", "path": "nope"},
                                                   {"name": "b", "path": "also-nope"}]})
    assert len(check_repo(repo)) == 2


def test_check_tree_walks_every_repository_under_a_directory(tmp_path):
    _repo(tmp_path, "good", GOOD_DEPLOYMENTS)
    _repo(tmp_path, "plain")
    _repo(tmp_path, "bad", {"services": [{"name": "a", "path": "missing"}]})

    looked_at, problems = check_tree(tmp_path)

    assert looked_at == 3
    assert [p.repo for p in problems] == ["bad"]


# --- the command ----------------------------------------------------------
def test_check_exits_zero_on_a_clean_repo(tmp_path, capsys):
    repo = _repo(tmp_path, "routing", GOOD_DEPLOYMENTS)
    assert cli.main(["check", str(repo)]) == 0
    assert "ok" in capsys.readouterr().out


def test_check_exits_one_so_ci_can_gate_on_it(tmp_path, capsys):
    repo = _repo(tmp_path, "routing", {"deployments": [{"name": "a"}, {"name": "b"}]})
    assert cli.main(["check", str(repo)]) == 1
    assert "default: true" in capsys.readouterr().err


def test_check_all_reports_each_bad_repository(tmp_path, capsys):
    _repo(tmp_path, "good", GOOD_DEPLOYMENTS)
    _repo(tmp_path, "bad-one", {"services": [{"name": "a", "path": "missing"}]})
    _repo(tmp_path, "bad-two", {"deployments": [{"name": "a"}, {"name": "b"}]})

    assert cli.main(["check", str(tmp_path), "--all"]) == 1

    err = capsys.readouterr().err
    assert "bad-one" in err and "bad-two" in err and "2 error(s)" in err


def test_check_on_a_missing_directory_is_a_usage_error(tmp_path):
    assert cli.main(["check", str(tmp_path / "nope")]) == 2


# --- the pre-flight pass --------------------------------------------------
def test_index_refuses_a_bad_manifest_and_writes_nothing(tmp_path, capsys):
    repo = _repo(tmp_path, "routing", {"deployments": [{"name": "a"}, {"name": "b"}]})
    db = tmp_path / "x.db"

    assert cli.main(["index", str(repo), "--db", str(db)]) == 1

    assert not db.exists(), "the store is not even opened"
    assert "Nothing was indexed" in capsys.readouterr().err


def test_index_all_checks_every_repo_before_indexing_any(tmp_path, capsys):
    """The point of the pass: one bad repository stops the sweep before the good ones are
    written, rather than partway through."""
    _repo(tmp_path, "good", GOOD_DEPLOYMENTS)
    _repo(tmp_path, "bad", {"deployments": [{"name": "a"}, {"name": "b"}]})
    db = tmp_path / "x.db"

    assert cli.main(["index-all", str(tmp_path), "--db", str(db)]) == 1

    assert not db.exists()
    assert "bad/mind1.json" in capsys.readouterr().err


def test_skip_manifest_check_indexes_anyway(tmp_path):
    """An escape hatch, because one unfixable manifest in a fleet should not make the
    fleet unindexable. It still fails for that repository, as it did before."""
    _repo(tmp_path, "good")
    _repo(tmp_path, "bad", {"deployments": [{"name": "a"}, {"name": "b"}]})
    db = tmp_path / "x.db"

    rc = cli.main(["index-all", str(tmp_path), "--db", str(db), "--skip-manifest-check"])

    assert rc == 0 and db.exists()


def test_a_clean_fleet_indexes_exactly_as_before(tmp_path):
    _repo(tmp_path, "orders")
    db = tmp_path / "x.db"
    assert cli.main(["index-all", str(tmp_path), "--db", str(db)]) == 0


def test_the_problem_line_names_the_repository_and_the_file(tmp_path):
    repo = _repo(tmp_path, "routing", {"deployments": [{"name": "a"}, {"name": "b"}]})
    p = check_repo(repo)[0]
    assert p.render().startswith("routing/mind1.json: ") and p.level == ERROR


def test_one_unreadable_manifest_no_longer_aborts_a_whole_sweep(tmp_path):
    """Rulebooks are collected before the resilient per-repo loop, and that collection
    read every manifest. One bad file stopped the sweep before anything was indexed,
    which is not what `index_all` promises. It is now recorded as a failed repository."""
    from mind1.indexing import index_all
    from mind1.store.sqlite import SqliteStore

    _repo(tmp_path, "good")
    bad = _repo(tmp_path, "bad")
    (bad / "mind1.json").write_text("{not json")
    store = SqliteStore(str(tmp_path / "x.db"))

    res = index_all(tmp_path, store)

    assert [s["slug"] for s in res["ok"]] == ["good"]
    assert [name for name, _ in res["failed"]] == ["bad"]


def test_the_manifest_file_is_named_once_not_twice(tmp_path):
    """`ManifestError` names the file, and so does the problem line. Both read as
    `routing/mind1.json: mind1.json: ...`."""
    repo = _repo(tmp_path, "routing", {"deployments": [{"name": "a"}, {"name": "b"}]})
    assert check_repo(repo)[0].render().count("mind1.json") == 1
