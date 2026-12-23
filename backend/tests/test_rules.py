from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

from app.rules import Rules, RulesError, current_rules, load_rules

# backend/tests/test_rules.py -> repo root locally; /app/tests/... -> "/" in the container
# (where ./config is mounted at /config).
RULES_FILE = Path(__file__).resolve().parents[2] / "config" / "rules.yaml"


def _valid_data() -> dict:
    return yaml.safe_load(RULES_FILE.read_text())


def _write(tmp_path: Path, data: dict) -> Path:
    p = tmp_path / "rules.yaml"
    p.write_text(yaml.safe_dump(data))
    return p


def test_default_rules_load() -> None:
    rules = load_rules(RULES_FILE)
    assert isinstance(rules, Rules)
    assert rules.wall_thickness_min_mm == 1.0
    assert rules.draft_angle_min_deg == 1.0
    assert (rules.handle_diameter_mm.min, rules.handle_diameter_mm.max) == (20, 35)
    assert (rules.handle_length_mm.min, rules.handle_length_mm.max) == (120, 200)
    assert (rules.coupling_clearance_mm.min, rules.coupling_clearance_mm.max) == (0.1, 0.3)
    assert rules.cavity_margin_min_percent == 10
    assert rules.regression_deviation_threshold_percent == 20


def test_rejects_negative_wall_thickness(tmp_path: Path) -> None:
    data = _valid_data()
    data["wall_thickness_min_mm"] = -1.0
    with pytest.raises(RulesError, match="wall_thickness_min_mm"):
        load_rules(_write(tmp_path, data))


def test_rejects_missing_required_key(tmp_path: Path) -> None:
    data = _valid_data()
    del data["handle_length_mm"]
    with pytest.raises(RulesError, match="handle_length_mm"):
        load_rules(_write(tmp_path, data))


def test_rejects_inverted_range(tmp_path: Path) -> None:
    data = _valid_data()
    data["handle_diameter_mm"] = {"min": 40, "max": 20}
    with pytest.raises(RulesError, match="handle_diameter_mm"):
        load_rules(_write(tmp_path, data))


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(RulesError, match="not found"):
        load_rules(tmp_path / "nope.yaml")


# ------------------------------------------------- new keys, strictness, reload


def test_default_values_of_the_new_keys() -> None:
    rules = load_rules(RULES_FILE)
    assert rules.roundtrip_volume_error_max_percent == 0.5
    assert (rules.oring_squeeze_percent.min, rules.oring_squeeze_percent.max) == (10, 30)
    assert rules.oring_groove_fill_max_percent == 85


ALL_KEYS = sorted(_valid_data())
REGRESSION = "regression_deviation_threshold_percent"


@pytest.mark.parametrize("key", [k for k in ALL_KEYS if k != REGRESSION])
def test_every_key_but_the_regression_threshold_is_required_and_not_null(tmp_path: Path, key: str) -> None:
    data = _valid_data()
    data[key] = None
    with pytest.raises(RulesError, match=key):
        load_rules(_write(tmp_path, data))
    del data[key]
    with pytest.raises(RulesError, match=f"{key}: Field required"):
        load_rules(_write(tmp_path, data))


def test_the_regression_threshold_may_be_null_absent_or_a_number(tmp_path: Path) -> None:
    data = _valid_data()
    data[REGRESSION] = None
    assert load_rules(_write(tmp_path, data)).regression_deviation_threshold_percent is None
    del data[REGRESSION]
    assert load_rules(_write(tmp_path, data)).regression_deviation_threshold_percent is None
    data[REGRESSION] = 1.0
    assert load_rules(_write(tmp_path, data)).regression_deviation_threshold_percent == 1.0


@pytest.mark.parametrize("bad", ["1.0", True, [1], {"min": 1}, float("inf"), float("nan")])
def test_wrong_types_are_refused(tmp_path: Path, bad: object) -> None:
    data = _valid_data()
    data["wall_thickness_min_mm"] = bad
    with pytest.raises(RulesError, match="wall_thickness_min_mm"):
        load_rules(_write(tmp_path, data))


@pytest.mark.parametrize("key", [k for k, v in _valid_data().items() if isinstance(v, dict)])
def test_every_range_needs_min_and_max_in_order(tmp_path: Path, key: str) -> None:
    data = _valid_data()
    data[key] = {"min": 30, "max": 10}
    with pytest.raises(RulesError, match=rf"{key}: .*min \(30.*must be <= max \(10"):
        load_rules(_write(tmp_path, data))
    data[key] = {"min": 30}
    with pytest.raises(RulesError, match=f"{key}.max: Field required"):
        load_rules(_write(tmp_path, data))


def test_unknown_key_is_refused(tmp_path: Path) -> None:
    with pytest.raises(RulesError, match="wall_thicknes_min_mm"):
        load_rules(_write(tmp_path, {**_valid_data(), "wall_thicknes_min_mm": 2}))


def test_current_rules_follow_the_file(tmp_path: Path) -> None:
    import hashlib
    import os

    path = _write(tmp_path, _valid_data())
    first = current_rules(path)
    assert first.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert current_rules(path) is first  # unchanged file: not read again

    _write(tmp_path, {**_valid_data(), "wall_thickness_min_mm": 2.0})
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))  # whatever the clock's resolution
    second = current_rules(path)
    assert second.rules.wall_thickness_min_mm == 2.0 and second.sha256 != first.sha256

    path.write_text("wall_thickness_min_mm: [")  # a broken edit is an error, not the old rules
    with pytest.raises(RulesError, match="not valid YAML"):
        current_rules(path)
    path.unlink()
    with pytest.raises(RulesError, match="not found"):
        current_rules(path)
    _write(tmp_path, _valid_data())
    assert current_rules(path).sha256 == first.sha256


def test_rules_endpoint(client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    r = client.get("/api/v1/rules")
    assert r.status_code == 200
    body = r.json()
    assert set(body["rules"]) == set(ALL_KEYS) and body["rules"][REGRESSION] == 20
    assert body["rules"]["handle_diameter_mm"] == {"min": 20, "max": 35} and len(body["sha256"]) == 64

    broken = tmp_path / "rules.yaml"
    broken.write_text("wall_thickness_min_mm: -1")
    monkeypatch.setattr("app.rules.get_settings", lambda: SimpleNamespace(rules_path=str(broken)))
    r = client.get("/api/v1/rules")
    assert r.status_code == 503 and "wall_thickness_min_mm" in r.json()["detail"]
