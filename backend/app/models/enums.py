from __future__ import annotations

import enum


class DocKind(enum.StrEnum):
    agent_prompt = "agent_prompt"
    orchestration = "orchestration"
    skill = "skill"
    other = "other"


class ItemKind(enum.StrEnum):
    skill = "skill"
    tool = "tool"
    mcp_server = "mcp_server"


class ItemStatus(enum.StrEnum):
    draft = "draft"
    published = "published"
    deprecated = "deprecated"


class AgentStatus(enum.StrEnum):
    draft = "draft"
    testing = "testing"
    published = "published"
    deprecated = "deprecated"


class ModelTier(enum.StrEnum):
    planner = "planner"
    worker = "worker"


class RunStatus(enum.StrEnum):
    pending = "pending"
    running = "running"
    succeeded = "succeeded"
    failed = "failed"
    blocked = "blocked"


class ActorType(enum.StrEnum):
    user = "user"
    agent = "agent"
    system = "system"
    policy = "policy"


class EventStatus(enum.StrEnum):
    ok = "ok"
    error = "error"
    blocked = "blocked"
    flagged = "flagged"


class ArtifactKind(enum.StrEnum):
    step = "step"
    iges = "iges"
