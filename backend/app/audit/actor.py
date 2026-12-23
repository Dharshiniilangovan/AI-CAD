from __future__ import annotations

from dataclasses import dataclass

from app.models.enums import ActorType


@dataclass(frozen=True)
class Actor:
    type: ActorType
    name: str

    @classmethod
    def user(cls, name: str = "user") -> "Actor":
        return cls(ActorType.user, name)

    @classmethod
    def agent(cls, name: str, version: int | None = None) -> "Actor":
        return cls(ActorType.agent, f"{name}@v{version}" if version is not None else name)

    @classmethod
    def system(cls, name: str = "system") -> "Actor":
        return cls(ActorType.system, name)

    @classmethod
    def policy(cls, name: str) -> "Actor":
        return cls(ActorType.policy, name)


SYSTEM = Actor(ActorType.system, "system")
