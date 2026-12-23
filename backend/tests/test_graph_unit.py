"""Graph tests that need neither Neo4j nor a database: mapping, diff, query hygiene."""
from __future__ import annotations

import asyncio
import copy
import logging
from typing import Any

import pytest

from app import main
from app.graph import builder, schema
from app.graph.builder import GraphBuildError, build_payload, resolve_mate_endpoint
from app.graph.diff import diff_design_graphs, diff_mapping, values_equal
from tests.graph_helpers import default_design, source_from_data, variant

D = "d1"


def payload(data: dict[str, Any] | None = None, **kw: Any) -> builder.GraphPayload:
    return build_payload(source_from_data(data or default_design(), **kw))


# ------------------------------------------------------------------ payload mapping


def test_default_design_payload_counts() -> None:
    p = payload()
    assert len(p.features) == 9 and len(p.mates) == 4 and len(p.artifacts) == 2
    assert len(p.parameters) == 27  # every scalar leaf of the spec
    # 29 feature->parameter links + 3 spec leaves no feature uses
    assert len(p.feature_parameters) == 29 and len(p.design_parameter_keys) == 3
    assert p.expected_counts() == {"nodes": 1 + 9 + 27 + 2 + 1, "relationships": 9 + 4 + 32 + 2 + 3}


def test_design_node_properties() -> None:
    p = payload(parent_version=None)
    assert p.design == {
        "key": "d1:1", "design_id": "d1", "version": 1, "name": "demo", "parent_version": None,
        "spec_sha256": "s" * 64, "created_by": "cad-mcp", "created_at": "2026-12-20T00:00:00+00:00",
        "total_volume_mm3": 49912.6, "parts_valid": True,
    }  # fmt: skip
    assert p.parent_key is None
    child = payload(version=3, parent_version=2)
    assert child.parent_key == "d1:2" and child.design["parent_version"] == 2


def test_feature_properties_are_json_and_flattened() -> None:
    by_name = {f["props"]["name"]: f["props"] for f in payload().features}
    handle = by_name["handle"]
    assert handle["key"] == "d1:1:handle" and handle["type"] == "handle"
    assert handle["design_id"] == "d1" and handle["version"] == 1 and handle["ordinal"] == 0
    assert handle["p_wall_thickness_mm"] == 1.6 and handle["m_min_wall_thickness_mm"] == 1.6
    import json

    assert json.loads(handle["parameters_json"])["grip_diameter_mm"] == 26
    assert json.loads(handle["metrics_json"])["measured_draft_angle_deg"] == 1.5
    assert by_name["cavity"]["m_fits_inside_body"] is True
    # lists stay in the JSON only: they are not scalar leaves
    assert "m_bbox_mm" not in by_name["end_cap"]
    assert json.loads(by_name["end_cap"]["metrics_json"])["bbox_mm"][2] == 12.0
    assert [f["props"]["name"] for f in payload().features][:3] == ["handle", "neck", "boss"]


def test_parameters_hang_off_the_feature_that_owns_them() -> None:
    p = payload()
    links = {(x["feature"], x["parameter"]) for x in p.feature_parameters}

    def has(feature: str, path: str) -> bool:
        return (f"d1:1:{feature}", f"d1:1:{path}") in links

    assert has("handle", "handle.wall_thickness_mm") and has("boss", "neck.head_angle_deg")
    assert has("neck", "neck.length_mm") and not has("neck", "neck.head_angle_deg")
    # renamed in the feature: end_cap's length_mm is the handle's end_cap_length_mm
    assert has("end_cap", "handle.end_cap_length_mm")
    # one spec leaf, two owners
    assert has("socket", "head_coupling.stem_diameter_mm") and has("brush_head", "head_coupling.stem_diameter_mm")
    assert has("brush_head", "brush_head.length_mm")
    assert has("end_cap_o_ring_groove", "seal.groove_depth_mm") and has("coupling_shaft_seal_groove", "seal.groove_depth_mm")
    # spec leaves nothing owns hang off the design
    assert sorted(p.design_parameter_keys) == [
        "d1:1:seal.groove_at_coupling", "d1:1:seal.groove_at_end_cap", "d1:1:seal.ipx7_required",
    ]  # fmt: skip
    values = {x["props"]["name"]: x["props"]["value"] for x in p.parameters}
    assert values["neck.head_angle_deg"] == 10.0 and values["seal.ipx7_required"] is True
    assert all(x["props"]["design_id"] == "d1" and x["props"]["version"] == 1 for x in p.parameters)


def test_without_seals_the_groove_parameters_belong_to_the_design() -> None:
    p = payload(variant(drop_grooves=True))
    assert len(p.features) == 7 and len(p.mates) == 2
    assert {k.split(":", 2)[2] for k in p.design_parameter_keys} == {
        "seal.ipx7_required", "seal.groove_at_end_cap", "seal.groove_at_coupling",
        "seal.groove_depth_mm", "seal.groove_width_mm", "seal.o_ring_cross_section_mm",
    }  # fmt: skip


def test_mates_map_to_features() -> None:
    mates = {(m["a"], m["b"], m["kind"]): m["clearance_mm"] for m in payload().mates}
    assert mates == {
        ("d1:1:brush_head", "d1:1:socket", "insert"): 0.2,
        ("d1:1:end_cap", "d1:1:cavity", "insert"): 0.2,
        ("d1:1:end_cap_o_ring_groove", "d1:1:cavity", "seal"): 0.2,
        ("d1:1:coupling_shaft_seal_groove", "d1:1:brush_head", "seal"): 0.2,
    }


def test_resolve_mate_endpoint_rules() -> None:
    names = {"socket", "cavity", "brush_head", "weird"}
    assert resolve_mate_endpoint("weird", names) == "weird"  # a feature name
    assert resolve_mate_endpoint("handle_body.cavity_opening", names) == "cavity"  # alias
    assert resolve_mate_endpoint("anything.socket", names) == "socket"  # last segment
    assert resolve_mate_endpoint("end_cap.spigot", names) is None  # alias to a missing feature
    assert resolve_mate_endpoint("nope", names) is None


@pytest.mark.parametrize("side", ["a", "b"])
def test_unmappable_mate_endpoint_fails_with_a_readable_error(side: str) -> None:
    data = default_design()
    data["mates"][1][side] = "end_cap.flange"
    with pytest.raises(GraphBuildError) as caught:
        payload(data)
    message = str(caught.value)
    assert "'end_cap.flange'" in message and "does not map to any feature" in message
    assert "'end_cap.spigot'" in message or "'handle_body.cavity_opening'" in message  # names the mate
    assert "brush_head" in message  # lists the features it could have meant


def test_mate_to_a_missing_feature_fails() -> None:
    data = variant(drop_grooves=True)
    data["mates"].append({"a": "end_cap.o_ring_groove", "b": "handle_body.cavity_opening", "kind": "seal", "clearance_mm": 0.2})
    with pytest.raises(GraphBuildError, match="'end_cap.o_ring_groove' does not map"):
        payload(data)


def test_bad_features_fail() -> None:
    data = default_design()
    data["features"].append(copy.deepcopy(data["features"][0]))
    with pytest.raises(GraphBuildError, match="'handle' appears twice"):
        payload(data)
    data = default_design()
    data["features"][2].pop("name")
    with pytest.raises(GraphBuildError, match="feature #2 has no usable name"):
        payload(data)


def test_unknown_feature_types_keep_their_parameters_locally() -> None:
    data = default_design()
    data["features"].append({"name": "gadget", "type": "gadget", "parameters": {"size_mm": 3, "nested": {"x": 1}}, "metrics": {}})
    p = payload(data)
    names = {x["props"]["name"] for x in p.parameters}
    assert {"features.gadget.size_mm", "features.gadget.nested.x"} <= names
    assert ("d1:1:gadget", "d1:1:features.gadget.size_mm") in {(x["feature"], x["parameter"]) for x in p.feature_parameters}
    assert next(f for f in p.features if f["key"] == "d1:1:gadget")["props"]["p_nested_x"] == 1


def test_scalar_leaves_and_flat_properties() -> None:
    assert builder.scalar_leaves({"a": 1, "b": {"c": True, "d": "x", "e": None, "f": [1, 2]}}) == {
        "a": 1, "b.c": True, "b.d": "x",
    }  # fmt: skip
    assert builder.flat_properties("p_", {"a": {"b": 2}}) == {"p_a_b": 2}


def test_without_an_audit_event_there_is_no_agent_run() -> None:
    p = payload(with_run=False)
    assert p.agent_run is None
    assert p.expected_counts() == {"nodes": 1 + 9 + 27 + 2, "relationships": 9 + 4 + 32 + 2}


# --------------------------------------------------------------- query hygiene


class RecordingTx:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def run(self, query: str, **params: Any) -> Any:
        self.calls.append((query, params))

        class _Result:
            def single(self) -> dict[str, int]:
                return {"c": 0}

        return _Result()


def test_cypher_is_parameterised_and_built_from_constants() -> None:
    evil = "x'}) DETACH DELETE n //"
    data = default_design()
    data["features"].append({"name": evil, "type": evil, "parameters": {evil: 1}, "metrics": {evil: 2}})
    data["mates"].append({"a": evil, "b": "socket", "kind": evil, "clearance_mm": 1})
    p = payload(data, design_id="d'1")
    tx = RecordingTx()
    builder._write(tx, p)

    assert len(tx.calls) >= 15
    for query, params in tx.calls:
        assert "DETACH DELETE n //" not in query and "d'1" not in query and evil not in query
        assert "$" in query or query.startswith("CALL {")  # values come in as parameters
    sent = repr([params for _, params in tx.calls])
    assert evil in sent  # ... and the data really is passed along, as data


def test_schema_statements() -> None:
    assert len(schema.CONSTRAINTS) == 6
    for label, prop in schema.UNIQUE_PROPERTY.items():
        assert any(f"(n:{label}) REQUIRE n.{prop} IS UNIQUE" in c and "IF NOT EXISTS" in c for c in schema.CONSTRAINTS)
    assert len(schema.INDEXES) == 6 and all("IF NOT EXISTS" in i and "n.design_id" in i for i in schema.INDEXES)
    assert not any("APOC" in s.upper() or "NODE KEY" in s.upper() for s in (*schema.CONSTRAINTS, *schema.INDEXES))


class FakeDriver:
    def __init__(self) -> None:
        self.statements: list[str] = []

    def session(self) -> Any:
        driver = self

        class _Session:
            def __enter__(self) -> Any:
                return self

            def __exit__(self, *a: Any) -> None:
                return None

            def run(self, statement: str) -> Any:
                driver.statements.append(statement)

                class _R:
                    def consume(self) -> None:
                        return None

                return _R()

        return _Session()


def test_ensure_schema_runs_everything_and_ensure_once_only_once() -> None:
    schema.forget_schema_state()
    driver = FakeDriver()
    schema.ensure_schema_once(driver)
    schema.ensure_schema_once(driver)
    assert driver.statements == [*schema.CONSTRAINTS, *schema.INDEXES]
    schema.forget_schema_state()


def test_startup_hook_continues_when_neo4j_is_down(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from neo4j.exceptions import ServiceUnavailable

    class Down:
        def session(self) -> Any:
            raise ServiceUnavailable("Couldn't connect to neo4j:7687")

    schema.forget_schema_state()
    monkeypatch.setattr(main, "get_driver", lambda: Down())
    with caplog.at_level(logging.WARNING, logger="app.main"):
        assert asyncio.run(main.ensure_graph_schema()) is False
    assert "Could not create the Neo4j schema" in caplog.text
    # ... and it tries again next time rather than remembering the failure
    ok = FakeDriver()
    monkeypatch.setattr(main, "get_driver", lambda: ok)
    assert asyncio.run(main.ensure_graph_schema()) is True and len(ok.statements) == 12
    schema.forget_schema_state()


# ------------------------------------------------------------------------ diff


def graph(data: dict[str, Any]) -> dict[str, Any]:
    p = payload(data)
    names = {f["key"]: f["props"]["name"] for f in p.features}
    return {
        "features": {
            f["props"]["name"]: {
                "type": f["props"]["type"],
                "parameters": data_feature(data, f["props"]["name"])["parameters"],
                "metrics": data_feature(data, f["props"]["name"])["metrics"],
            }
            for f in p.features
        },
        "mates": [{"a": names[m["a"]], "b": names[m["b"]], "kind": m["kind"], "clearance_mm": m["clearance_mm"]} for m in p.mates],
        "parameters": {x["props"]["name"]: x["props"]["value"] for x in p.parameters},
        "design_metrics": {"total_volume_mm3": 1.0},
    }


def data_feature(data: dict[str, Any], name: str) -> dict[str, Any]:
    return next(f for f in data["features"] if f["name"] == name)


def test_diff_identical_graphs() -> None:
    a = graph(default_design())
    d = diff_design_graphs(a, copy.deepcopy(a))
    assert d["features_added"] == d["features_removed"] == d["features_changed"] == []
    assert d["mates_changed"] == d["parameters_changed"] == [] and d["design_metrics_changed"] == {}
    assert d["summary"]["features_unchanged"] == 9 and d["summary"]["features_changed"] == 0


def test_diff_wall_thickness_change() -> None:
    d = diff_design_graphs(graph(variant()), graph(variant(wall=2.2)))
    assert d["features_added"] == [] and d["features_removed"] == []
    (changed,) = d["features_changed"]
    assert changed["feature"] == "handle"
    assert changed["parameters"] == {"wall_thickness_mm": {"from": 1.6, "to": 2.2}}
    assert changed["metrics"] == {"min_wall_thickness_mm": {"from": 1.6, "to": 2.2}}
    assert d["parameters_changed"] == [{"name": "handle.wall_thickness_mm", "from": 1.6, "to": 2.2}]
    assert d["summary"]["features_unchanged"] == 8 and d["summary"]["feature_parameters_changed"] == 1


def test_diff_added_and_removed_features_and_mates() -> None:
    full, bare = graph(variant()), graph(variant(drop_grooves=True))
    removed = diff_design_graphs(full, bare)
    assert removed["features_removed"] == [
        {"name": "end_cap_o_ring_groove", "type": "seal_groove"},
        {"name": "coupling_shaft_seal_groove", "type": "seal_groove"},
    ]
    assert removed["features_added"] == [] and removed["summary"]["features_removed"] == 2
    assert {(m["a"], m["change"]) for m in removed["mates_changed"]} == {
        ("end_cap_o_ring_groove", "removed"), ("coupling_shaft_seal_groove", "removed"),
    }  # fmt: skip
    assert {x["name"] for x in removed["parameters_changed"]} == {"seal.ipx7_required"}
    added = diff_design_graphs(bare, full)
    assert [f["name"] for f in added["features_added"]] == ["end_cap_o_ring_groove", "coupling_shaft_seal_groove"]
    assert {m["change"] for m in added["mates_changed"]} == {"added"}


def test_diff_mate_clearance_change_and_feature_type_change() -> None:
    a = graph(default_design())
    b = copy.deepcopy(a)
    b["mates"][0]["clearance_mm"] = 0.3
    b["features"]["neck"]["type"] = "taper"
    d = diff_design_graphs(a, b)
    assert d["mates_changed"] == [
        {"a": "brush_head", "b": "socket", "kind": "insert", "change": "changed", "clearance_mm": {"from": 0.2, "to": 0.3}}
    ]
    (changed,) = d["features_changed"]
    assert changed["feature"] == "neck" and changed["type"] == {"from": "neck", "to": "taper"}


def test_diff_added_and_removed_parameters_and_metrics() -> None:
    a = {"features": {"f": {"type": "t", "parameters": {"x": 1}, "metrics": {"m": 1}}}, "mates": [], "parameters": {"p": 1}, "design_metrics": {}}
    b = {"features": {"f": {"type": "t", "parameters": {"y": 2}, "metrics": {}}}, "mates": [], "parameters": {"q": 2}, "design_metrics": {"v": 3}}
    d = diff_design_graphs(a, b)
    assert d["features_changed"][0]["parameters"] == {"x": {"from": 1, "to": None}, "y": {"from": None, "to": 2}}
    assert d["features_changed"][0]["metrics"] == {"m": {"from": 1, "to": None}}
    assert {x["name"] for x in d["parameters_changed"]} == {"p", "q"}
    assert d["design_metrics_changed"] == {"v": {"from": None, "to": 3}}


def test_diff_float_tolerance() -> None:
    assert values_equal(1.6, 1.6 + 1e-12) and values_equal(1e9, 1e9 * (1 + 1e-10))
    assert not values_equal(1.6, 1.6 * (1 + 1e-8))
    assert values_equal(30, 30.0) and values_equal(0, 0.0) and not values_equal(0.0, 1e-300)
    assert values_equal([1.0, 2.0], (1.0, 2.0 + 1e-12)) and not values_equal([1, 2], [1, 3, 4])
    assert not values_equal(True, 1) and not values_equal(1, True) and values_equal(True, True)
    assert values_equal({"a": [1.0]}, {"a": [1.0 + 1e-12]}) and not values_equal({"a": 1}, {"b": 1})
    assert diff_mapping({"x": 1.0}, {"x": 1.0 + 1e-12}) == {}
    a, b = graph(default_design()), graph(default_design())
    b["features"]["handle"]["metrics"]["length_mm"] *= 1 + 1e-12
    assert diff_design_graphs(a, b)["features_changed"] == []
    b["features"]["handle"]["metrics"]["length_mm"] *= 1 + 1e-6
    assert len(diff_design_graphs(a, b)["features_changed"]) == 1
