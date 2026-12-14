"""Unit tests for scripts/select_tests.py diff-based test selection."""

from __future__ import annotations

from scripts.select_tests import classify_changes


def test_ignored_files_skip_ci():
    res = classify_changes(["docs/plan/inbox.md", ".github/ISSUE_TEMPLATE/bug_report.yml"])
    assert res["mode"] == "skip"
    assert res["code_changed"] is False
    assert res["cross_os_changed"] is False


def test_docs_only_runs_doc_tests_only():
    res = classify_changes(["docs/manual.md", "README.md"])
    assert res["mode"] == "docs"
    assert res["code_changed"] is False
    assert res["deps_changed"] is False
    assert res["packaging_changed"] is True
    assert res["cross_os_changed"] is False
    assert res["test_files"] == ["tests/test_docs_consistency.py", "tests/test_docs_links.py"]


def test_mesh_only_selects_mesh_and_orient_without_unrelated_tui():
    res = classify_changes(["bambu_cli/mesh/geometry.py"])
    assert res["mode"] == "affected"
    assert res["code_changed"] is True
    assert res["cross_os_changed"] is False
    selected = set(res["test_files"])
    assert "tests/test_mesh_geometry_formats.py" in selected
    assert "tests/test_tui_orient.py" in selected
    assert "tests/test_tui_dashboard.py" not in selected
    assert "tests/test_production_purity.py" in selected
    assert "tests/test_check_layers.py" in selected


def test_tui_shared_css_selects_all_tui_tests():
    res = classify_changes(["bambu_cli/tui/styles.tcss"])
    assert res["mode"] == "affected"
    assert res["packaging_changed"] is True
    assert res["cross_os_changed"] is False
    selected = set(res["test_files"])
    assert "tests/test_tui_settings.py" in selected
    assert "tests/test_tui_orient.py" in selected
    assert "tests/test_tui_confirm.py" in selected


def test_core_full_forces_full_mode():
    res = classify_changes(["bambu_cli/constants.py"])
    assert res["mode"] == "full"
    assert res["packaging_changed"] is True
    assert res["test_files"] == []


def test_deleted_test_file_forces_full_mode():
    res = classify_changes(["tests/test_some_old_thing.py"], deleted_files=["tests/test_some_old_thing.py"])
    assert res["mode"] == "full"


def test_cross_os_changed_for_slicer_and_paths():
    assert classify_changes(["bambu_cli/slicer/cmd.py"])["cross_os_changed"] is True
    assert classify_changes(["bambu_cli/paths.py"])["cross_os_changed"] is True
    assert classify_changes(["bambu_cli/fault_catalog.py"])["cross_os_changed"] is False


def test_deps_changed_for_pyproject_and_lockfile():
    res = classify_changes(["uv.lock"])
    assert res["mode"] == "full"
    assert res["deps_changed"] is True
    assert res["cross_os_changed"] is True


def test_contracts_change_selects_contract_and_schema_tests():
    res = classify_changes(["bambu_cli/contracts/status.py"])
    assert res["mode"] == "affected"
    selected = set(res["test_files"])
    assert "tests/contracts/test_schema_validation.py" in selected
    assert "tests/test_json_contract_query.py" in selected


def test_patch_string_target_selects_test():
    # test_doctor_and_safety.py patches bambu_cli.commands.doctor.load_config
    res = classify_changes(["bambu_cli/commands/doctor.py"])
    assert res["mode"] == "affected"
    assert "tests/test_doctor_and_safety.py" in set(res["test_files"])
