"""Decision traces: why a subject has its current answer, kept as Meko conversation turns.

A trace never holds the fact itself. Drafts are private to their author, and turns are readable by everyone on the
account, so a trace names the record id, the people, the dates and the rule that decided.
"""

import json
import time
import logging
from datetime import datetime, timezone
from typing import Protocol

from .core import RecallError, required, subject_key

LEDGER_AGENT = "atlas_recall:ledger"
READ_ATTEMPTS = 3
RULES = {
    "stored": "No visible record for this subject, so the fact waits as a private draft.",
    "superseded": "Same author with an equal or newer date: the older version moves to history.",
    "conflict": "Another author holds a different fact: a person must choose.",
    "stale_rejected": "The observation is older than the record in place, so nothing changed.",
    "approved": "A person approved this version; it is now shared.",
    "rejected": "A person rejected this version; it was removed.",
}


class Ledger(Protocol):
    def note(self, subject: str, outcome: str, actor: str, **details) -> None: ...


class MekoLedger:
    """One Meko conversation per subject; one turn per decision."""

    def __init__(self, store):
        self._store = store
        self._conversations: dict[str, str] = {}

    def _conversation(self, subject: str) -> str:
        if subject not in self._conversations:
            created = self._store.call("conversation_create", agent_id=LEDGER_AGENT, title=f"Decisions: {subject}",
                                       session_id=f"atlas-recall/{subject}")
            self._conversations[subject] = required(created.get("id"), "Meko conversation id")
        return self._conversations[subject]

    def note(self, subject: str, outcome: str, actor: str, **details) -> None:
        """The decision is already stored. A lost trace is logged, never reported as a failed decision."""
        try:
            conversation = self._conversation(subject)
            facts = {key: value for key, value in details.items() if value is not None}
            entry = {"subject": subject, "outcome": outcome, "actor": actor,
                     "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **facts}
            self._store.call(
                "conversation_add_message", conversation_id=conversation, agent_id=LEDGER_AGENT,
                input=f"{actor} on {subject}", output=outcome, reasoning=RULES[outcome],
                metadata=json.dumps(entry, ensure_ascii=False))
        except RecallError as exc:
            logging.getLogger(__name__).warning("Decision trace for %s was not saved: %s", outcome, exc)

    def why(self, subject: str) -> dict:
        key = subject_key(subject)
        conversation = self._conversation(key)
        for attempt in range(1, READ_ATTEMPTS + 1):
            try:
                data = self._store.call("conversation_get", conversation_id=conversation,
                                        agent_id=LEDGER_AGENT, include_messages=True)
                break
            except RecallError:
                # Seen right after an approval: the same read succeeds a moment later.
                if attempt == READ_ATTEMPTS:
                    raise
                time.sleep(attempt)
        messages = data.get("messages")
        if not isinstance(messages, list):
            raise RecallError("Meko conversation_get returned no message list")
        decisions = []
        for message in messages:
            meta = message.get("metadata") if isinstance(message, dict) else None
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except ValueError:
                    meta = None
            if isinstance(meta, dict) and meta.get("subject") == key and meta.get("outcome") in RULES:
                decisions.append({**{k: v for k, v in meta.items() if k != "subject"},
                                  "rule": message.get("reasoning")})
        decisions.sort(key=lambda item: str(item.get("at")))
        return {"subject": key, "decisions": decisions}
