"""Owner dialog channel protocol and deterministic mock implementation (§12.1)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, runtime_checkable

from .models import Answer, Option

type DialogLevel = Literal["info", "warning", "error"]


@runtime_checkable
class UserDialogChannel(Protocol):
    """Abstract channel for notifying the owner and asking idempotent questions (§12.1)."""

    async def notify(self, text: str, *, level: DialogLevel = "info") -> None:
        """Send a non-blocking informational, warning, or error message."""
        ...

    async def ask_choice(
        self,
        question_id: str,
        text: str,
        options: list[Option],
        timeout_s: int,
        default: str | None,
    ) -> Answer:
        """Ask an idempotent multiple-choice question, falling back to default on timeout."""
        ...

    async def ask_text(
        self,
        question_id: str,
        text: str,
        timeout_s: int,
    ) -> Answer:
        """Ask an idempotent free-text question."""
        ...


@dataclass(slots=True)
class MockDialogChannel:
    """Deterministic in-memory UserDialogChannel for unit and planner tests."""

    scripted_answers: dict[str, str | None] = field(default_factory=dict)
    timed_out_questions: set[str] = field(default_factory=set)
    notifications: list[tuple[DialogLevel, str]] = field(default_factory=list)
    asked_questions: list[dict[str, Any]] = field(default_factory=list)
    _answered_cache: dict[str, Answer] = field(default_factory=dict)

    async def notify(self, text: str, *, level: DialogLevel = "info") -> None:
        """Record notification in memory."""
        self.notifications.append((level, text))

    async def ask_choice(
        self,
        question_id: str,
        text: str,
        options: list[Option],
        timeout_s: int,
        default: str | None,
    ) -> Answer:
        """Return cached Answer if already asked, scripted choice, or timeout fallback."""
        if question_id in self._answered_cache:
            return self._answered_cache[question_id]

        self.asked_questions.append(
            {
                "kind": "choice",
                "question_id": question_id,
                "text": text,
                "options": [opt.to_dict() for opt in options],
                "timeout_s": timeout_s,
                "default": default,
            }
        )

        if question_id in self.timed_out_questions or question_id not in self.scripted_answers:
            answer = Answer(
                question_id=question_id,
                value=default,
                timed_out=True,
                answered_at=datetime.now(tz=UTC),
                channel="mock",
            )
        else:
            chosen = self.scripted_answers[question_id]
            valid_ids = {opt.id for opt in options}
            if chosen is not None and chosen not in valid_ids:
                raise ValueError(
                    f"MockDialogChannel answer {chosen!r} not in options {sorted(valid_ids)}"
                )
            answer = Answer(
                question_id=question_id,
                value=chosen,
                timed_out=False,
                answered_at=datetime.now(tz=UTC),
                channel="mock",
            )

        self._answered_cache[question_id] = answer
        return answer

    async def ask_text(
        self,
        question_id: str,
        text: str,
        timeout_s: int,
    ) -> Answer:
        """Return cached Answer if already asked, scripted text, or timeout Answer."""
        if question_id in self._answered_cache:
            return self._answered_cache[question_id]

        self.asked_questions.append(
            {
                "kind": "text",
                "question_id": question_id,
                "text": text,
                "timeout_s": timeout_s,
            }
        )

        if question_id in self.timed_out_questions or question_id not in self.scripted_answers:
            answer = Answer(
                question_id=question_id,
                value=None,
                timed_out=True,
                answered_at=datetime.now(tz=UTC),
                channel="mock",
            )
        else:
            answer = Answer(
                question_id=question_id,
                value=self.scripted_answers[question_id],
                timed_out=False,
                answered_at=datetime.now(tz=UTC),
                channel="mock",
            )

        self._answered_cache[question_id] = answer
        return answer
