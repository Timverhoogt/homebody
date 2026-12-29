"""Conservative selection must not confuse a focused developer check with a release gate."""

import pytest
import yaml

from tools import checks
from tools.checks import select_changed


@pytest.fixture
def repository(tmp_path):
    names = [
        "test_runtime.py",
        "test_voice_live.py",
        "test_kids_mode.py",
        "test_owner_boundary.py",
        "test_github_repositories.py",
        "test_workspace.py",
        "test_docs.py",
        "test_other.py",
        "test_ui_motion_browser.py",
        "test_workspace_browser.py",
        "test_kids_status_browser.py",
    ]
    directory = tmp_path / "tests"
    directory.mkdir()
    for name in names:
        (directory / name).write_text("# selection fixture\n")
    return tmp_path


def test_voice_change_keeps_cross_mode_and_owner_coverage(repository):
    units, browsers, reason = select_changed(["homebody/voice_live.py"], repository)
    assert {
        "tests/test_voice_live.py",
        "tests/test_kids_mode.py",
        "tests/test_runtime.py",
        "tests/test_owner_boundary.py",
    } <= set(units)
    assert "tests/test_other.py" not in units
    assert "tests/test_kids_status_browser.py" in browsers


@pytest.mark.parametrize(
    "path",
    ["homebody/config.py", "tests/conftest.py", "pyproject.toml", "homebody/new_shared_helper.py", "tools/checks.py"],
)
def test_shared_and_unknown_changes_fall_back_to_all_units(repository, path):
    units, browsers, reason = select_changed([path], repository)
    assert "tests/test_other.py" in units
    assert all(not p.endswith("_browser.py") for p in units)
    assert "tests/test_workspace_browser.py" in browsers


def test_explicit_new_test_is_included(repository):
    assert select_changed(["tests/test_other.py"], repository)[0] == ["tests/test_other.py"]


def test_docs_only_selection_is_small(repository):
    assert select_changed(["docs/setup.md"], repository)[0] == ["tests/test_docs.py"]


def test_no_changes_is_not_an_empty_green_gate(repository):
    assert "tests/test_other.py" in select_changed([], repository)[0]


def test_unknown_plus_known_is_not_partial(repository):
    units, _, _ = select_changed(["homebody/voice_live.py", "homebody/unknown.py"], repository)
    assert "tests/test_other.py" in units


def test_browser_shards_partition_discovered_modules_once_including_new_files():
    modules = checks.test_files(checks.ROOT, True) + ["tests/test_brand_new_browser.py"]
    shards = checks.browser_shards(modules)
    assert len(shards) == 3 and all(shards)
    assert sorted(module for shard in shards for module in shard) == sorted(modules)
    assert shards == checks.browser_shards(list(reversed(modules)))


def test_browser_shards_balance_runtime_not_file_count():
    modules = ["a.py", "b.py", "c.py", "d.py", "e.py"]
    weights = dict(zip(modules, [20, 10, 10, 10, 10], strict=True))
    shards = checks.browser_shards(modules, weights)
    assert [sum(weights[m] for m in shard) for shard in shards] == [20, 20, 20]


def test_ci_executes_all_browser_shards_with_distinct_evidence():
    job = yaml.safe_load((checks.ROOT / ".github/workflows/ci.yml").read_text())["jobs"]["test"]
    lanes = job["strategy"]["matrix"]["include"]
    browsers = [lane for lane in lanes if lane["lane"] == "browser"]
    assert sorted(lane["shard"] for lane in browsers) == list(range(1, checks.BROWSER_SHARDS + 1))
    assert any("browser --browser-shard ${{ matrix.shard }}" in step.get("run", "") for step in job["steps"])
    upload = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert "matrix.shard" in upload["with"]["name"] and "matrix.shard" in job["name"]


@pytest.mark.parametrize(
    "args",
    [["release"], ["changed"], ["unit"], ["browser", "tests/test_ui_motion_browser.py"]],
)
def test_sharding_only_applies_to_the_complete_browser_profile(monkeypatch, args):
    monkeypatch.setattr("sys.argv", ["checks.py", *args, "--browser-shard", "1", "--dry-run"])
    with pytest.raises(SystemExit) as exc:
        checks.main()
    assert exc.value.code == 2
