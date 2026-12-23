"""The planner's pure parts: schema, checks on the model's output, ordering, and the two LLM client
arguments it needs. No database, no model."""
from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from app.llm import LLMError, LLMOutputError
from app.models.enums import ModelTier
from app.schemas.plans import PROMPT_MAX_CHARS, DesignContext, PlanDraft, PlanIn, PlanStep
from app.seed import AGENTS, PLANNER_PROMPT_FILE
from app.services import planner_service as ps
from tests.conftest import make_llm, ollama_reply

NAMES = ("a_agent", "b_agent", "c_agent", "d_agent")
CANDIDATES = [ps.Candidate(n, 1, 0.8 - i / 10, {"summary": n}) for i, n in enumerate(NAMES)]
PUBLISHED = {n: 1 for n in NAMES} | {"far_agent": 2}
KNOWN = set(PUBLISHED) | {"draft_agent"}


def step(step_id: str, agent: str, depends_on: list[str] | None = None, version: int = 1) -> dict[str, Any]:
    return {
        "step_id": step_id,
        "agent_name": agent,
        "agent_version": version,
        "purpose": "p",
        "depends_on": depends_on or [],
        "reason": "r",
    }


def gap(capability: str = "Grow wings", **changes: Any) -> dict[str, Any]:
    return {
        "capability": capability,
        "required_inputs": ["span_mm"],
        "required_outputs": ["wing_geometry"],
        "tools_needed": ["build_wing"],
        "reason": "nobody does wings",
    } | changes


def draft_dict(
    steps: list[dict[str, Any]], gaps: list[dict[str, Any]] | None = None, names: Any = NAMES, **changes: Any
) -> dict[str, Any]:
    """A consistent reply: every candidate is a step or skipped, every step and gap has its need."""
    used = [s["agent_name"] for s in steps]
    gaps = gaps or []
    return {
        "requirements": [{"need": f"work of {n}", "covered_by": n, "why": "its outputs"} for n in used]
        + [{"need": g["capability"], "covered_by": None, "why": "no output"} for g in gaps],
        "steps": steps,
        "skipped_agents": [{"agent_name": n, "reason": "not needed"} for n in names if n not in used],
        "gaps": gaps,
        "notes": [],
    } | changes


def problems(steps: list[dict[str, Any]], gaps: Any = None, published: Any = None, **changes: Any) -> list[str]:
    draft = PlanDraft.model_validate(draft_dict(steps, gaps, **changes))
    return ps.check_draft(draft, CANDIDATES, PUBLISHED if published is None else published, KNOWN)


# ----------------------------------------------------------------- checks


def test_valid_drafts_pass() -> None:
    assert problems([step("s1", "a_agent")]) == []
    assert problems([step("s1", "a_agent"), step("s2", "b_agent", ["s1"]), step("s3", "c_agent", ["s1", "s2"])]) == []
    assert problems([], [gap()]) == []
    assert problems([step("s1", "a_agent")], [gap()]) == []


@pytest.mark.parametrize(
    "agent,message",
    [
        ("ghost_agent", "'ghost_agent' does not exist"),
        ("draft_agent", "'draft_agent' is not published"),
        ("far_agent", "'far_agent' is not one of the candidates"),
    ],
)
def test_step_agent_must_be_a_published_candidate(agent: str, message: str) -> None:
    found = problems([step("s1", "a_agent"), step("s2", agent)])
    assert len(found) == 1 and "step 's2'" in found[0] and message in found[0]


def test_agent_unpublished_while_the_model_was_thinking() -> None:
    found = problems([step("s1", "a_agent")], published={n: 1 for n in NAMES[1:]})
    assert found == ["step 's1': agent 'a_agent' is no longer published; use only the candidate agents"]


def test_agent_version_must_be_the_published_one() -> None:
    assert problems([step("s1", "a_agent", version=2)]) == [
        "step 's1': agent_version of 'a_agent' must be 1, not 2"
    ]


def test_duplicate_agent_and_duplicate_step_id() -> None:
    found = problems([step("s1", "a_agent"), step("s2", "a_agent")])
    assert found == ["step 's2': agent 'a_agent' is already used; use each agent once"]
    assert problems([step("s1", "a_agent"), step("s1", "b_agent")]) == ["step 's1': the step_id is used twice"]


@pytest.mark.parametrize(
    "first,second,bad",
    [
        (["s2"], ["s1"], "step 's1': depends_on 's2'"),  # a cycle
        (["s2"], [], "step 's1': depends_on 's2'"),  # forward reference
        (["s1"], [], "step 's1': depends_on 's1'"),  # itself
        ([], ["s9"], "step 's2': depends_on 's9'"),  # no such step
    ],
)
def test_depends_on_only_names_earlier_steps(first: list[str], second: list[str], bad: str) -> None:
    (found,) = problems([step("s1", "a_agent", first), step("s2", "b_agent", second)])
    assert found.startswith(bad) and "not an earlier step" in found


def test_every_candidate_is_a_step_or_skipped_exactly_once() -> None:
    skip = lambda *names: [{"agent_name": n, "reason": "r"} for n in names]  # noqa: E731
    one = [step("s1", "a_agent")]
    (found,) = problems(one, skipped_agents=skip("b_agent", "c_agent"))
    assert found.startswith("candidate 'd_agent' is missing")
    (found,) = problems(one, skipped_agents=skip("a_agent", "b_agent", "c_agent", "d_agent"))
    assert "'a_agent' is both a step and in skipped_agents" in found
    (found,) = problems(one, skipped_agents=skip("b_agent", "c_agent", "d_agent", "ghost_agent"))
    assert "'ghost_agent' is not one of the candidates" in found
    (found,) = problems(one, skipped_agents=skip("b_agent", "b_agent", "c_agent", "d_agent"))
    assert "'b_agent' more than once" in found


def test_requirements_must_match_steps_and_gaps() -> None:
    need = lambda by: {"need": "n", "covered_by": by, "why": "w"}  # noqa: E731
    one = [step("s1", "a_agent")]
    assert "requirements is empty" in problems(one, requirements=[])[0]
    (found,) = problems(one, requirements=[need("a_agent"), need("b_agent")])
    assert "'b_agent' covers work, but it is not a step" in found
    (found,) = problems(one + [step("s2", "b_agent")], requirements=[need("a_agent")])
    assert "'b_agent' is a step, but no requirement is covered_by it" in found
    # An unmet need may not disappear: without this the plan would say "ready".
    (found,) = problems(one, requirements=[need("a_agent"), need(None)])
    assert "covered by no agent, but gaps is empty" in found


def test_empty_plan_is_refused_and_all_problems_are_reported_together() -> None:
    assert "the plan has no steps and no gaps" in problems([])
    assert len(problems([step("s1", "ghost_agent", ["s7"]), step("s1", "a_agent", version=9)])) == 4


# --------------------------------------------------------------- ordering


@pytest.mark.parametrize(
    "deps,groups",
    [
        ({}, []),
        ({"s1": []}, [["s1"]]),
        ({"s1": [], "s2": [], "s3": []}, [["s1", "s2", "s3"]]),
        ({"s1": [], "s2": ["s1"], "s3": ["s2"]}, [["s1"], ["s2"], ["s3"]]),
        (
            {"s1": [], "s2": ["s1"], "s3": ["s1"], "s4": ["s1", "s3"], "s5": ["s1", "s2", "s3", "s4"]},
            [["s1"], ["s2", "s3"], ["s4"], ["s5"]],
        ),
        ({"s1": [], "s2": ["s1"], "s3": []}, [["s1", "s3"], ["s2"]]),
    ],
)
def test_parallel_groups(deps: dict[str, list[str]], groups: list[list[str]]) -> None:
    steps = [PlanStep.model_validate(step(s, "a", d)) for s, d in deps.items()]
    result = ps.parallel_groups(steps)
    assert result == groups
    # Topological: everything a step needs is in an earlier group.
    position = {s: i for i, g in enumerate(result) for s in g}
    assert all(position[d] < position[s] for s, ds in deps.items() for d in ds)


# ----------------------------------------------------------- schema and prompt


@pytest.mark.parametrize("where", ["skipped_agents", "steps", "gaps"])
def test_blank_reasons_are_refused(where: str) -> None:
    data = draft_dict([step("s1", "a_agent")], [gap()])
    data[where][0]["reason"] = "  "
    with pytest.raises(ValidationError, match="must not be blank"):
        PlanDraft.model_validate(data)


def test_the_model_writes_its_analysis_first() -> None:
    assert next(iter(PlanDraft.model_json_schema()["properties"])) == "requirements"


def test_plan_input_limits() -> None:
    assert PlanIn(prompt="  x  ").prompt == "x"
    assert len(PlanIn(prompt="x" * PROMPT_MAX_CHARS).prompt) == PROMPT_MAX_CHARS
    for bad in ({"prompt": "x" * (PROMPT_MAX_CHARS + 1)}, {"prompt": " \n "}, {"prompt": "x", "version": 1}):
        with pytest.raises(ValidationError):
            PlanIn.model_validate(bad)


def test_prompt_document_names_no_registered_agent() -> None:
    """Its examples use made-up agents, so the document cannot act as a routing table."""
    content = PLANNER_PROMPT_FILE.read_text()
    assert not [a.name for a in AGENTS if a.name in content]
    for field in PlanDraft.model_fields:
        assert f"`{field}`" in content


def test_messages_carry_the_manifests_and_the_design() -> None:
    design = DesignContext(
        design_id=uuid.uuid4(), version=4, name="demo", source="graph", summary=["handle: length_mm=150"]
    )
    system, user = ps.build_messages("SYSTEM", "Do it", CANDIDATES, design)
    assert system == {"role": "system", "content": "SYSTEM"}
    assert "Request: Do it" in user["content"] and "'demo' version 4" in user["content"]
    assert "- handle: length_mm=150" in user["content"]
    assert [c["name"] for c in json.loads(user["content"].split("Candidate agents:\n")[1])] == list(NAMES)
    assert "existing design" not in ps.build_messages("S", "Do it", CANDIDATES, None)[1]["content"]


def test_feature_lines() -> None:
    assert ps._feature_line({"name": "handle", "type": "handle", "parameters": {"b": 2, "a": 1}}) == "handle: a=1, b=2"
    assert ps._feature_line({"name": "g1", "type": "seal_groove"}) == "g1 (seal_groove)"


# ---------------------------------------------- the LLM client's num_ctx and validate


class Answer(BaseModel):
    answer: int


MSGS = [{"role": "user", "content": "q"}]


def test_num_ctx_is_sent_only_when_given() -> None:
    client, fake = make_llm(*[ollama_reply('{"answer": 1}')] * 2)
    client.chat_structured(MSGS, ModelTier.planner, Answer)
    client.chat_structured(MSGS, ModelTier.planner, Answer, num_ctx=12288)
    assert fake.requests[0]["options"] == {"temperature": 0.2}
    assert fake.requests[1]["options"] == {"temperature": 0.2, "num_ctx": 12288}


def test_validate_problems_go_back_to_the_model_and_share_the_retry_limit() -> None:
    client, fake = make_llm(ollama_reply("junk"), ollama_reply('{"answer": 1}'), ollama_reply('{"answer": 2}'))
    seen: list[tuple[int, bool]] = []

    def validate(a: Answer, is_last: bool) -> list[str]:
        seen.append((a.answer, is_last))
        return [] if a.answer == 2 else ["too small", "and odd"]

    r = client.chat_structured(MSGS, "worker", Answer, validate=validate)
    assert r.parsed.answer == 2 and r.attempts == 3
    assert seen == [(1, False), (2, True)]  # the schema error used up the first attempt
    assert fake.requests[2]["messages"][-2] == {"role": "assistant", "content": '{"answer": 1}'}
    feedback = fake.requests[2]["messages"][-1]["content"]
    assert "- too small\n- and odd" in feedback and "complete, corrected JSON" in feedback


def test_validate_never_satisfied_is_an_output_error() -> None:
    client, fake = make_llm(*[ollama_reply('{"answer": 1}')] * 3)
    with pytest.raises(LLMOutputError, match="3 attempt.*nope"):
        client.chat_structured(MSGS, "worker", Answer, validate=lambda a, last: ["nope"])
    assert len(fake.requests) == 3


def test_read_timeout_is_per_call_and_defaults_to_the_setting() -> None:
    import httpx

    from app.config import Settings
    from app.llm import LLMClient

    seen: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json=ollama_reply('{"answer": 1}'))

    client = LLMClient(
        Settings(ollama_base_url="http://ollama.test", llm_timeout_seconds=7),
        transport=httpx.MockTransport(handler),
    )
    client.chat_structured(MSGS, "worker", Answer)
    client.chat_structured(MSGS, "planner", Answer, timeout=181)
    assert seen == [7, 181]

    slow, _ = make_llm(httpx.ReadTimeout("slow"), llm_timeout_seconds=7)
    with pytest.raises(LLMError, match="within the timeout \\(181s read"):
        slow.chat_structured(MSGS, "planner", Answer, timeout=181)


def test_planner_timeout_default_is_at_least_180_seconds() -> None:
    from app.config import Settings

    assert Settings.model_fields["planner_timeout_seconds"].default >= 180
