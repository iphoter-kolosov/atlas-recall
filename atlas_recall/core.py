"""Subject, visibility and review rules. Only the store talks to Meko."""

import json
import logging
import re
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timezone
from typing import Protocol

HISTORY_LIMIT = 10
EVIDENCE_LIMIT = 200_000
DOCUMENT_HITS = 2  # passages shown beside a pending fact
DELETE_RETRY_DELAYS = (1.0, 4.0)
LEARNINGS_AGENT = "atlas_recall:learnings"
SUBJECT_PATTERN = r"\w[\w./-]*:\w[\w./-]*"


class RecallError(Exception):
    """Safe to show to a client. Never include a store payload or user input."""


class Store(Protocol):
    def list_all(self) -> list[dict]: ...
    def search(self, query: str, limit: int) -> list[dict]: ...
    def add(self, text: str, metadata: dict) -> str: ...
    def delete(self, memory_id: str, author: str) -> None: ...
    def put_evidence(self, text: str) -> str: ...
    def get_evidence(self, digest: str) -> str: ...
    def documents(self, query: str, limit: int) -> list[dict]: ...  # passages of the team's own files
    def promote(self, memory_id: str) -> bool: ...  # False: Meko has no such row
    def withdraw(self, memory_id: str) -> bool: ...  # False: it was not in the shared zone


def required(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RecallError(f"{name} must be a non-empty string")
    return value.strip()


def subject_key(value: str) -> str:
    key = required(value, "subject").lower()
    if not re.fullmatch(SUBJECT_PATTERN, key):
        raise RecallError("subject must be an area:thing key")
    return key


def _date(value: str) -> str:
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value:
            return value
    except (TypeError, ValueError):
        pass
    raise RecallError("observed must be a calendar date in YYYY-MM-DD format")


def _normalized(fact: str) -> str:
    return " ".join(fact.casefold().split())


def _words(text: str) -> set[str]:
    return set(re.findall(r"\w+(?:-\w+)*", text.casefold()))


def _named(query: set[str], record: "Record") -> int:
    """Semantic search blurs names: 'Project-03' and 'Project-02' embed alike. Count exact ones."""
    area = record.subject.split(":", 1)[0]
    identifiers = {word for word in query if any(ch.isdigit() for ch in word)}
    return 2 * (area in query) + len(identifiers & _words(record.fact))


def _metadata(row: dict, marker: str = "ar") -> dict | None:
    meta = row.get("metadata")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except ValueError:
            return None
    if isinstance(meta, dict) and type(meta.get(marker)) is int and meta[marker] == 1:
        return meta
    return None


@dataclass
class Record:
    id: str
    subject: str
    fact: str
    author: str
    source: str
    observed: str
    status: str
    approved_by: str | None = None
    history: list[dict] = field(default_factory=list)
    evidence: str | None = None  # SHA-256 of the stored original
    promoted: str | None = None  # id of the copy that every datapack member can read
    retired: list[str] = field(default_factory=list)  # copies of replaced versions, to be withdrawn

    @classmethod
    def from_row(cls, row: dict, meta: dict) -> "Record":
        status = meta.get("ar_status")
        if status not in ("private", "shared", "conflict"):
            raise RecallError("Invalid Atlas record status in Meko")
        history = meta.get("ar_history", [])
        fields = ("fact", "author", "source", "observed", "replaced_at")
        if not isinstance(history, list) or not all(
            isinstance(h, dict) and all(isinstance(h.get(k), str) and h[k] for k in fields)
            for h in history
        ):
            raise RecallError("Invalid Atlas history in Meko")
        promoted, retired = meta.get("ar_promoted"), meta.get("ar_retired", [])
        if not isinstance(retired, list) or not all(isinstance(copy, str) for copy in (promoted or "", *retired)):
            raise RecallError("Invalid Atlas copy ids in Meko")
        reviewer = meta.get("ar_approved_by")
        if status == "shared":
            reviewer = required(reviewer, "ar_approved_by")
        return cls(
            required(row.get("id"), "memory id"),
            subject_key(meta.get("ar_subject")),
            required(row.get("memory"), "memory"),
            required(meta.get("ar_author"), "ar_author"),
            required(meta.get("ar_source"), "ar_source"),
            _date(meta.get("ar_observed")),
            status,
            reviewer if status == "shared" else None,
            history[-HISTORY_LIMIT:],
            meta.get("ar_evidence"),
            promoted,
            retired,
        )

    def metadata(self) -> dict:
        return {"ar": 1, **{f"ar_{key}": value for key, value in asdict(self).items()
                           if key not in ("id", "fact")
                           and (value or key not in ("evidence", "promoted", "retired"))}}

    def view(self, agent: str) -> dict:
        if self.status != "shared" and self.author != agent:
            raise RecallError("Record is not visible to this agent")
        data = self.public()
        # Approving a draft must not publish its earlier, unapproved versions.
        data["history"] = [h for h in data["history"]
                           if h.get("approved_by") or h.get("author") == agent]
        return data

    def public(self) -> dict:
        data = asdict(self)
        del data["retired"]
        for key in ("evidence", "promoted"):
            if not data[key]:
                del data[key]
        return data

    def archived(self) -> dict:
        return {
            **({"evidence": self.evidence} if self.evidence else {}),
            "fact": self.fact, "author": self.author, "source": self.source,
            "observed": self.observed, "approved_by": self.approved_by,
            "replaced_at": datetime.now(timezone.utc).isoformat(),
        }

    def revision_history(self) -> list[dict]:
        return (self.history + [self.archived()])[-HISTORY_LIMIT:]


def _index(store: Store) -> dict[str, list[Record]]:
    by_subject: dict[str, list[Record]] = {}
    for row in store.list_all():
        meta = _metadata(row)
        if meta is not None:
            record = Record.from_row(row, meta)
            by_subject.setdefault(record.subject, []).append(record)
    return by_subject


def _remove(store: Store, record: Record) -> None:
    """Meko sometimes reports an error on delete. Repeating a delete is safe, unlike an add."""
    for delay in (*DELETE_RETRY_DELAYS, None):
        try:
            store.delete(record.id, record.author)
            return
        except RecallError:
            if all(row.get("id") != record.id for row in store.list_all()):
                return
            if delay is None:
                raise
            time.sleep(delay)


def _save(store: Store, record: Record, remove: list[Record]) -> Record:
    # Metadata is immutable. Never delete on an ambiguous/failed add.
    new_id = required(store.add(record.fact, record.metadata()), "new memory id")
    if any(old.id == new_id for old in remove):
        raise RecallError("Meko returned the old memory id during replacement")
    for old in remove:
        try:
            _remove(store, old)
        except RecallError as exc:
            raise RecallError(
                f"New record added but cleanup failed. Review Meko before retrying. {exc}"
            ) from exc
    return replace(record, id=new_id)


def _attempt(problem: str, step, *args) -> list[str]:
    """Run a step that is safe to repeat. A lasting failure becomes a warning for the reviewer."""
    for delay in (*DELETE_RETRY_DELAYS, None):
        try:
            step(*args)
            break
        except RecallError as exc:
            if delay is None:
                return [f"{problem}. {exc}"]
            time.sleep(delay)
    return []


def _one(records: list[Record]) -> Record | None:
    if len(records) > 1:
        raise RecallError("Duplicate Atlas records in one lane. Human review required")
    return next(iter(records), None)


class AtlasRecall:
    """The four agent operations. The caller identity is fixed for the session."""

    def __init__(self, store: Store, agent: str, ledger=None):
        self.store = store
        self.agent = required(agent, "ATLAS_RECALL_AGENT")
        self.ledger = ledger

    def _active(self, records: list[Record]) -> Record | None:
        draft = _one([r for r in records if r.status == "private" and r.author == self.agent])
        shared = _one([r for r in records if r.status == "shared"])
        return draft or shared

    def _conflicts(self, records: list[Record]) -> list[dict]:
        warnings = []
        for record in records:
            if record.status != "conflict":
                continue
            warning = {
                "subject": record.subject,
                "authors": sorted({r.author for r in records if r.status != "conflict"}
                                  | {record.author}),
                "author": record.author,
            }
            if record.author == self.agent:
                warning["record"] = record.view(self.agent)
            warnings.append(warning)
        return warnings

    def remember(self, subject: str, fact: str, source: str, observed: str | None = None,
                 evidence: str | None = None) -> dict:
        key = subject_key(subject)
        fact = required(fact, "fact")
        source = required(source, "source")
        if evidence is not None and len(required(evidence, "evidence").encode()) > EVIDENCE_LIMIT:
            raise RecallError(f"evidence is larger than {EVIDENCE_LIMIT} bytes. Pass the relevant passage")
        when = (_date(observed) if observed is not None
                else datetime.now(timezone.utc).date().isoformat())
        records = _index(self.store).get(key, [])
        active = self._active(records)
        dispute = _one([r for r in records if r.author == self.agent and r.status == "conflict"])

        def result(outcome: str, record: Record | None) -> dict:
            if self.ledger and outcome != "already_known":
                self.ledger.note(key, outcome, self.agent, record=record.id if record else None, observed=when)
            return {"outcome": outcome, "record": record.view(self.agent) if record else None,
                    "conflicts": self._conflicts(records)}

        normalized = _normalized(fact)
        for existing in records:
            if existing.status == "shared" or existing.author == self.agent:
                if _normalized(existing.fact) == normalized:
                    return result("already_known", existing)
        for existing in (active, dispute):
            if existing and when < existing.observed:
                return result("stale_rejected", existing)
        if not active and any(r.status == "private" and when < r.observed for r in records):
            return result("stale_rejected", None)

        # A challenge never becomes active through a second remember call.
        # Also detect a disagreement with a private original, without returning it.
        other = any(r.author != self.agent and r.status != "conflict"
                    and _normalized(r.fact) != normalized for r in records)
        if dispute or other:
            outcome, status, previous = "conflict", "conflict", dispute
        elif active and active.author == self.agent:
            outcome, status, previous = "superseded", "private", active
        else:
            outcome, status, previous = "stored", "private", None

        history = previous.revision_history() if previous else []
        remove = [previous] if previous and previous.status != "shared" else []
        # Stored first: a fact must not claim an original that was never saved.
        digest = self.store.put_evidence(evidence) if evidence is not None else None
        saved = _save(self.store, Record("", key, fact, self.agent, source, when, status,
                                         history=history, evidence=digest), remove)
        records = [r for r in records if r not in remove] + [saved]
        return result(outcome, saved)

    def history(self, subject: str) -> dict:
        key = subject_key(subject)
        records = _index(self.store).get(key, [])
        active = self._active(records)
        return {"subject": key, "record": active.view(self.agent) if active else None,
                "conflicts": self._conflicts(records)}

    def subjects(self) -> dict:
        index = _index(self.store)
        subjects, conflicts, provenance = [], [], {}
        for key in sorted(index):
            records = index[key]
            active = self._active(records)
            warnings = self._conflicts(records)
            if active or warnings:
                subjects.append(key)
            if active:
                data = active.view(self.agent)
                previous = data.pop("history")
                del data["fact"], data["subject"]
                data["replaced"] = previous[-1] if previous else None
                provenance[key] = data
            conflicts.extend(warnings)
        return {"subjects": subjects, "provenance": provenance, "conflicts": conflicts}

    def recall(self, query: str, limit: int = 5) -> dict:
        query = required(query, "query")
        if type(limit) is not int or limit < 1:
            raise RecallError("limit must be a positive integer")
        # Hits supply order and subject only. Even the hit's id may be obsolete.
        hits = self.store.search(query, max(limit, 20))
        keys = dict.fromkeys(subject_key(m.get("ar_subject")) for row in hits
                             if (m := _metadata(row)) is not None)
        index = _index(self.store) if keys else {}
        found = [(key, self._active(index.get(key, []))) for key in keys]
        words = _words(query)
        # Stable: the search order decides wherever the query names nothing exact.
        found.sort(key=lambda item: -_named(words, item[1]) if item[1] else 0)
        visible, conflicts = [], []
        for key, active in found:
            conflicts.extend(self._conflicts(index.get(key, [])))
            if active:
                # Every agent turn pays for this reply in tokens; earlier versions are one history() call away.
                data = active.view(self.agent)
                del data["history"]
                visible.append(data)
            if len(visible) >= limit:
                break
        return {"records": visible, "conflicts": conflicts}


class Review:
    """Human operations, deliberately separate from the MCP dispatcher."""

    def __init__(self, store: Store, ledger=None, learnings: bool = False, documents: bool = False):
        self.store = store
        self.ledger = ledger
        self.learnings = learnings
        self.documents = documents

    def pending(self) -> list[dict]:
        index = _index(self.store)
        return [
            {**r.public(), **self._original(r), **self._team_documents(r), "replaces": [old.public() for old in records
                                       if old.id != r.id and old.status != "conflict"]}
            for records in index.values() for r in records if r.status != "shared"
        ]

    def _team_documents(self, record: Record) -> dict:
        """What the team's own files say. They inform the reviewer and never decide."""
        if not self.documents:
            return {}
        try:
            return {"documents": self.store.documents(record.fact, DOCUMENT_HITS)}
        except RecallError as exc:
            return {"documents_error": str(exc)}

    def _original(self, record: Record) -> dict:
        if not record.evidence:
            return {}
        try:
            return {"evidence_text": self.store.get_evidence(record.evidence)}
        except RecallError as exc:
            # The reviewer must see that the original could not be checked.
            return {"evidence_error": str(exc)}

    def _candidate(self, memory_id: str) -> tuple[Record, list[Record]]:
        for records in _index(self.store).values():
            for record in records:
                if record.id == memory_id and record.status != "shared":
                    return record, records
        raise RecallError("No pending Atlas record with that id")

    def reject(self, memory_id: str, by: str = "human") -> dict:
        by = required(by, "by")
        candidate, _ = self._candidate(memory_id)
        _remove(self.store, candidate)
        if self.ledger:
            self.ledger.note(candidate.subject, "rejected", by, record=candidate.id, author=candidate.author,
                             observed=candidate.observed)
        # An approval that failed earlier may have left a private copy of this text.
        warnings = (_attempt("A private copy of the rejected fact may remain in Meko", self._sweep, candidate.subject)
                    if self.learnings else [])
        return {"outcome": "rejected", "id": candidate.id, "subject": candidate.subject, **_warned(warnings)}

    def approve(self, memory_id: str, by: str = "human") -> dict:
        by = required(by, "by")
        candidate, records = self._candidate(memory_id)
        # A human choice settles the current baseline, including an unapproved
        # original being challenged. Other challenges still need a decision.
        replaced = [r for r in records if r.id != candidate.id and r.status != "conflict"]
        # A draft already carries its author's shared chain, even when a
        # challenger wins. Merge each chain once, independent of listing order.
        drafts = {r.author for r in records if r.status == "private" and r.history}
        history = list(candidate.history)
        for old in replaced:
            if old.status != "shared" or old.author not in drafts:
                history.extend(old.revision_history())
        history.sort(key=lambda entry: entry["replaced_at"])
        warnings, copy = [], None
        if self.learnings:
            try:
                copy = self._add_copy(candidate, by)
            except RecallError as exc:
                warnings.append(f"The approved fact is not in the shared zone. {exc}. {_retry(candidate.subject)}")
        retired = [old.promoted for old in replaced if old.promoted]
        retired += [left for old in replaced for left in old.retired if not self._withdrawn(left)]
        shared = replace(candidate, status="shared", approved_by=by, history=history[-HISTORY_LIMIT:],
                         promoted=copy, retired=retired)
        saved = self._save_shared(shared, replaced + [candidate])
        if self.ledger:
            self.ledger.note(saved.subject, "approved", by, record=saved.id, author=saved.author,
                             observed=saved.observed, replaced=[r.id for r in replaced] or None)
        warnings += self._sync(saved)
        return {"outcome": "approved", "record": saved.public(), **_warned(warnings)}

    # Learnings. The shared zone is read by every datapack member, so the order of steps is fixed:
    # private copy, approved record naming it, withdraw outdated copies, promote. Nothing is public
    # before the approval is stored, and every later step can be repeated by id.

    def share(self, subject: str) -> dict:
        """Bring the shared zone in line with the approved record. Safe to repeat."""
        key = subject_key(subject)
        if not self.learnings:
            raise RecallError("Sharing is off. Set ATLAS_RECALL_LEARNINGS=1 and MEKO_DATAPACK_ID")
        shared = [r for r in _index(self.store).get(key, []) if r.status == "shared"]
        if not shared:
            raise RecallError("No approved Atlas record for that subject")
        # An interrupted share leaves the same version twice, with and without its copy.
        record, *doubles = sorted(shared, key=lambda r: not r.promoted)
        if any(replace(r, id="", promoted=None, retired=[]) != replace(record, id="", promoted=None, retired=[])
               for r in doubles):
            raise RecallError("Duplicate Atlas records in one lane. Human review required")
        for double in doubles:
            _remove(self.store, double)
        if not (record.promoted and self._exists(record.promoted)):
            copy = self._add_copy(record, record.approved_by)
            # A listing can miss a row once. Withdrawing the lost id keeps it from living beside the new copy.
            retired = record.retired + ([record.promoted] if record.promoted else [])
            record = self._save_shared(replace(record, promoted=copy, retired=retired), [record])
        return {"outcome": "shared", "record": record.public(), **_warned(self._sync(record))}

    def _add_copy(self, record: Record, by: str) -> str:
        """A private row until promote(). It lacks the "ar" mark, so no read takes it for a record."""
        text = f"{record.subject}: {record.fact} (observed {record.observed}, approved by {by})"
        return required(self.store.add(text, {"ar_copy": 1, "ar_author": LEARNINGS_AGENT,
                                              "ar_subject": record.subject}), "copy id")

    def _save_shared(self, record: Record, remove: list[Record]) -> Record:
        try:
            return _save(self.store, record, remove)
        except RecallError:
            if record.promoted:
                for warning in _attempt("An unpublished private copy may remain in Meko", self._sweep, record.subject):
                    logging.getLogger(__name__).warning(warning)
            raise

    def _sync(self, record: Record) -> list[str]:
        if not (record.promoted or record.retired):
            return []
        warnings = []
        for copy in record.retired:
            warnings += _attempt(f"The outdated copy {copy} may still be in the shared zone",
                                 self.store.withdraw, copy)
        warnings += _attempt("An unused private copy may remain in Meko", self._sweep, record.subject, record.promoted)
        if record.promoted:
            warnings += _attempt("The approved fact is not confirmed in the shared zone", self._promote, record.promoted)
        return [f"{warning}. {_retry(record.subject)}" for warning in warnings]

    def _sweep(self, subject: str, keep: str | None = None) -> None:
        """Delete private copies of a subject that no record names."""
        rows = self.store.list_all()
        named = {keep} | {meta.get("ar_promoted") for row in rows if (meta := _metadata(row))}
        for row in rows:
            meta = _metadata(row, "ar_copy")
            if meta and meta.get("ar_subject") == subject and row["id"] not in named:
                self.store.delete(row["id"], LEARNINGS_AGENT)

    def _promote(self, copy: str) -> None:
        if not self.store.promote(copy):
            raise RecallError("Meko has no such copy")

    def _withdrawn(self, copy: str) -> bool:
        """Try once more to clear a leftover of an older version. If it fails, it stays on the list."""
        try:
            self.store.withdraw(copy)
            return True
        except RecallError:
            return False

    def _exists(self, copy: str) -> bool:
        # Promoting an id that is not a private row publishes nothing. It only tells whether the zone has it.
        return any(row.get("id") == copy for row in self.store.list_all()) or self.store.promote(copy)


def _warned(warnings: list[str]) -> dict:
    return {"warnings": warnings} if warnings else {}


def _retry(subject: str) -> str:
    return f"The approval stands. To finish, run: atlas-recall share {subject}"
