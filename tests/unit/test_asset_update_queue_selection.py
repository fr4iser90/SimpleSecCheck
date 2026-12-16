"""Unit tests for the server-side update-all queue selection helper."""
from application.helpers.asset_update_queue import select_updatable_assets


def _item(scanner, asset_id, *, enabled=True, timeout=None):
    update = {"enabled": enabled, "command": ["x"]}
    if timeout is not None:
        update["timeout_seconds"] = timeout
    return {"scanner": scanner, "asset": {"id": asset_id, "update": update}}


def test_selects_only_enabled_updates_in_list_order():
    assets = [
        _item("Trivy", "cache"),
        {"scanner": "Zap", "asset": {"id": "baseline_conf", "update": None}},
        _item("OWASP Dependency Check", "data", timeout=3600),
        {"scanner": "Nuclei", "asset": {"id": "templates"}},
    ]
    assert select_updatable_assets(assets) == [
        ("Trivy", "cache", 1800),
        ("OWASP Dependency Check", "data", 3600),
    ]


def test_disabled_update_is_skipped():
    assert select_updatable_assets([_item("Trivy", "cache", enabled=False)]) == []


def test_missing_timeout_defaults_to_1800():
    assert select_updatable_assets([_item("Trivy", "cache")]) == [("Trivy", "cache", 1800)]


def test_invalid_timeout_falls_back_to_default():
    assets = [_item("Trivy", "cache", timeout="not-a-number")]
    assert select_updatable_assets(assets) == [("Trivy", "cache", 1800)]


def test_items_without_scanner_or_id_are_skipped():
    assets = [
        {"scanner": "", "asset": {"id": "x", "update": {"enabled": True}}},
        {"scanner": "Trivy", "asset": {"update": {"enabled": True}}},
        _item("Trivy", "cache"),
    ]
    assert select_updatable_assets(assets) == [("Trivy", "cache", 1800)]


def test_empty_input():
    assert select_updatable_assets([]) == []