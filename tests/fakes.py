"""In-memory Meko-shaped rows and explicit, independently ranked search hits."""

import hashlib
import json
from copy import deepcopy

from atlas_recall.core import RecallError


def brief(record):
    """A record as recall() replies with it: without earlier versions."""
    return {key: value for key, value in record.items() if key != "history"}


class FakeStore:
    """`faults` maps a step to the failures left; `applied` reports a fault after the step took effect."""

    def __init__(self):
        self.rows = {}
        self.hits = None
        self.calls = []
        self.failure = None
        self.serial = 0
        self.originals = {}
        self.passages = []
        self.zone = {}
        self.published = []
        self.faults = {}
        self.applied = False

    def _step(self, name, effect):
        if not self.faults.get(name):
            return effect()
        self.faults[name] -= 1
        if self.applied:
            effect()
        raise RecallError(f"{name} failed")

    def promote(self, memory_id):
        """Like Meko: the row keeps its id and leaves the private listing."""
        def effect():
            if memory_id in self.rows:
                self.zone[memory_id] = self.rows.pop(memory_id)["memory"]
                self.published.append(self.zone[memory_id])
            return memory_id in self.zone
        return self._step("promote", effect)

    def withdraw(self, memory_id):
        return self._step("withdraw", lambda: self.zone.pop(memory_id, None) is not None)

    def list_all(self):
        self.calls.append(("list",))
        if self.failure == "list":
            raise RecallError("Listing failed")
        return deepcopy(list(self.rows.values()))

    def search(self, query, limit):
        self.calls.append(("search", query, limit))
        hits = self.hits if self.hits is not None else list(self.rows.values())
        return deepcopy(hits[:limit])

    def documents(self, query, limit):
        self.calls.append(("documents", query, limit))
        if self.failure == "documents":
            raise RecallError("Knowledge base search failed")
        return deepcopy(self.passages[:limit])

    def put_evidence(self, text):
        if self.failure == "evidence":
            raise RecallError("Upload failed")
        digest = hashlib.sha256(text.encode()).hexdigest()
        self.originals[digest] = text
        return digest

    def get_evidence(self, digest):
        if digest not in self.originals:
            raise RecallError("Original is missing")
        return self.originals[digest]

    def add(self, text, metadata):
        self.calls.append(("add", metadata["ar_author"]))
        if self.failure == "add":
            raise RecallError("Add failed")

        def effect():
            self.serial += 1
            memory_id = f"m{self.serial}"
            self.rows[memory_id] = {"id": memory_id, "memory": text, "metadata": deepcopy(metadata)}
            return memory_id
        return self._step("save" if metadata.get("ar") else "copy", effect)

    def delete(self, memory_id, author):
        self.calls.append(("delete", memory_id, author))
        if self.failure == "delete":
            raise RecallError("Delete failed")
        metadata = self.rows[memory_id]["metadata"]
        if isinstance(metadata, str):
            metadata = json.loads(metadata)
        if metadata["ar_author"] != author:
            raise AssertionError("Wrong writer")
        self._step("delete", lambda: self.rows.pop(memory_id))
