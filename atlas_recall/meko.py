"""Small Streamable HTTP MCP client for the Meko tools Atlas uses, plus the one REST call that MCP lacks."""

import base64
import hashlib
import json
import logging
import os
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from itertools import count
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import __version__
from .core import LEARNINGS_AGENT, RecallError, required

ENDPOINT = "https://mcp.mekodata.ai/mcp"
REST = "https://api.mekodata.ai/api/v1"
PAGE_SIZE = 100
# Meko answers an occasional gateway error. Only reads are safe to repeat: a repeated add duplicates.
READ_TOOLS = frozenset({"artifact_get", "conversation_get", "knowledgebase_document_status", "knowledgebase_search",
                        "memory_get_all", "memory_get_by_id", "memory_search"})
TRANSIENT_HTTP = frozenset({502, 503, 504})
RETRY_DELAYS = (1.0, 4.0)
PASSAGE_LIMIT = 1500
# Meko always returns its nearest passages. Measured 25.12: matching ones rerank at 1.0, unrelated ones at 0.0.
MIN_PASSAGE_SCORE = 0.5
DOCUMENT_LIMIT = 2_000_000
CONTENT_HEAD = 3072  # Meko sniffs the file type from the first bytes
INDEX_POLL_SECONDS = 3.0
INDEX_POLLS = 40
# The listing omits metadata, so a cold start reads every record. One by one that took 45 s for 40 records.
HYDRATE_WORKERS = 8
DOCUMENT_TYPES = {".md": "text/markdown", ".txt": "text/plain", ".pdf": "application/pdf"}
PROTOCOL = "2025-06-18"


class MekoError(RecallError):
    """Sanitized upstream failure. Meko responses may contain facts or credentials."""

    def __init__(self, message: str, *, status: int | None = None, lost: bool = False):
        super().__init__(message)
        self.status = status
        # No reply at all (timeout or broken connection): a read may be asked again.
        self.lost = lost


def load_api_key() -> str:
    value = os.environ.get("MEKO_API_KEY", "").strip()
    if value:
        return value
    path = Path(__file__).resolve().parents[1] / ".env"
    try:
        with path.open(encoding="utf-8") as lines:
            for line in lines:
                match = re.fullmatch(
                    r"""\s*(?:export\s+)?MEKO_API_KEY\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s#]*))\s*(?:#.*)?""",
                    line.rstrip(),
                )
                if match:
                    value = next(group for group in match.groups() if group is not None).strip()
                    if value:
                        return value
    except FileNotFoundError:
        pass
    except (OSError, UnicodeError):
        raise MekoError("Cannot load the project MEKO_API_KEY") from None
    raise MekoError("MEKO_API_KEY is required")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward either auth header to a redirect target.
        return None


def _check_error(data: dict, operation: str) -> None:
    if (data.get("isError") or data.get("error") not in (None, False)
            or data.get("success") is False or data.get("ok") is False
            or data.get("status") in ("error", "failed")):
        raise MekoError(f"Meko {operation} reported an error")


def _rpc_reply(response, request_id: int, operation: str) -> dict:
    def messages():
        if "text/event-stream" not in response.headers.get("Content-Type", "").lower():
            yield json.loads(response.read())
            return
        # A persistent SSE response can contain keepalives and notifications.
        # Return as soon as our response arrives, without waiting for EOF.
        fragments = []
        for raw in response:
            line = raw.decode("utf-8").rstrip("\r\n")
            if not line and fragments:
                yield json.loads("\n".join(fragments))
                fragments.clear()
            if line.startswith("data:"):
                fragments.append(line[5:].lstrip())
        if fragments:
            yield json.loads("\n".join(fragments))

    for message in messages():
        if not isinstance(message, dict):
            break
        if message.get("id") != request_id:
            if "error" in message and message.get("id") is None:
                _check_error(message, operation)
            continue
        _check_error(message, operation)
        result = message.get("result")
        if isinstance(result, dict):
            _check_error(result, operation)
            return result
        break
    raise MekoError(f"Meko {operation} returned no matching JSON-RPC result")


def _tool_payload(result: dict, tool: str) -> dict:
    payload = result.get("structuredContent")
    if payload is None:
        blocks = result.get("content")
        if not isinstance(blocks, list) or not blocks:
            raise MekoError(f"Meko {tool} returned no content")
        block = blocks[0]
        if not isinstance(block, dict) or not isinstance(block.get("text"), str):
            raise MekoError(f"Meko {tool} returned invalid text content")
        try:
            payload = json.loads(block["text"])
        except ValueError:
            if tool == "memory_delete_by_id":
                return {"message": block["text"]}
            raise MekoError(f"Meko {tool} returned invalid JSON content") from None
    if isinstance(payload, dict) and set(payload) == {"result"}:
        payload = payload["result"]
    if tool == "memory_delete_by_id" and isinstance(payload, str):
        return {"message": payload}
    if not isinstance(payload, dict):
        raise MekoError(f"Meko {tool} returned an invalid object")
    _check_error(payload, tool)
    return payload


def _rows(data: dict, fields: tuple[str, ...], operation: str) -> list[dict]:
    rows = next((data[k] for k in fields if k in data), None)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise MekoError(f"Meko {operation} returned an invalid row list")
    return rows


class MekoStore:
    """One lazy MCP session and conversation per server or CLI invocation."""

    def __init__(self, api_key: str, agent: str, *, timeout: float = 30, datapack: str | None = None,
                 workers: int = HYDRATE_WORKERS):
        self._workers = workers
        self.agent = required(agent, "ATLAS_RECALL_AGENT")
        self._key = required(api_key, "MEKO_API_KEY")
        self._timeout = timeout
        # None leaves the choice to Meko: the account's default datapack.
        self._datapack = datapack
        self._opener = build_opener(_NoRedirect)
        self._request_ids = count(1)
        self._session = None
        self._protocol = None
        self._conversation = None
        # Atlas never edits a memory in place, so a hydrated row cannot go stale.
        self._rows_by_id: dict[str, dict] = {}

    def _post(self, method: str, params: dict, *, notification: bool = False) -> dict:
        operation = params.get("name", method)
        request = {"jsonrpc": "2.0", "method": method, "params": params}
        request_id = None
        if not notification:
            request_id = request["id"] = next(self._request_ids)
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {self._key}",
            "x-api-key": self._key,
        }
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        if self._protocol:
            headers["MCP-Protocol-Version"] = self._protocol
        try:
            req = Request(ENDPOINT, json.dumps(request).encode(), headers=headers)
            with self._opener.open(req, timeout=self._timeout) as response:
                self._session = response.headers.get("mcp-session-id", self._session)
                if notification:
                    body = response.read().strip()
                    if body:
                        ack = json.loads(body)
                        if not isinstance(ack, dict):
                            raise MekoError(f"Meko {operation} returned an invalid response")
                        _check_error(ack, operation)
                    return {}
                return _rpc_reply(response, request_id, operation)
        except HTTPError as exc:
            exc.close()
            if exc.code == 404:
                self._session = self._protocol = self._conversation = None
            raise MekoError(f"Meko {operation} failed with HTTP {exc.code}", status=exc.code) from None
        except (URLError, TimeoutError) as exc:
            reason = getattr(exc, "reason", exc)
            detail = "timeout" if isinstance(reason, TimeoutError) else "connection failure"
            raise MekoError(f"Meko {operation} failed: {detail}", lost=True) from None
        except (OSError, HTTPException, ValueError):
            raise MekoError(f"Meko {operation} transport or response error") from None

    def _connect(self) -> None:
        self._session = self._protocol = None
        hello = self._post("initialize", {
            "protocolVersion": PROTOCOL,
            "capabilities": {},
            "clientInfo": {"name": "atlas-recall", "version": __version__},
        })
        self._protocol = required(hello.get("protocolVersion"), "Meko protocol version")
        self._post("notifications/initialized", {}, notification=True)
        # Meko sometimes fails the first call of a session. A second, empty
        # conversation costs nothing, unlike a repeated add.
        for delay in (*RETRY_DELAYS, None):
            try:
                created = self._call("conversation_create", agent_id=self.agent, title="Atlas Recall")
                break
            except MekoError:
                if delay is None:
                    raise
                time.sleep(delay)
        self._conversation = required(created.get("id"), "Meko conversation id")

    def _call(self, tool: str, **arguments) -> dict:
        if tool != "conversation_create":
            if self._conversation is None:
                self._connect()
            arguments.setdefault("conversation_id", self._conversation)
        if self._datapack:
            arguments["datapack_id"] = self._datapack
        delays = RETRY_DELAYS if tool in READ_TOOLS else ()
        for delay in (*delays, None):
            try:
                result = self._post("tools/call", {"name": tool, "arguments": arguments})
                break
            except MekoError as exc:
                # A cold start reads every record one by one, so a single lost
                # reply there must not fail the whole request.
                lost = exc.lost and tool == "memory_get_by_id"
                if delay is None or not (lost or exc.status in TRANSIENT_HTTP):
                    raise
                logging.getLogger(__name__).warning("%s; retrying in %ss", exc, delay)
                time.sleep(delay)
        return _tool_payload(result, tool)

    def call(self, tool: str, **arguments) -> dict:
        """A tool outside the memory operations, within the same session."""
        if self._conversation is None:
            self._connect()
        return self._call(tool, **arguments)

    def list_all(self) -> list[dict]:
        # Agents use a common Meko account. Never try to manage a different
        # account's rows, even if a datapack maintainer can list them.
        ids = [row["id"] for row in self._list(mine=True)]
        cold = [memory_id for memory_id in ids if memory_id not in self._rows_by_id]
        if self._workers > 1 and len(cold) > 1:
            # The listing has opened the session, so the threads share it and only read.
            with ThreadPoolExecutor(self._workers) as pool:
                list(pool.map(self._get, cold))
        return [self._get(memory_id) for memory_id in ids]

    def _list(self, **scope) -> list[dict]:
        page = 1
        rows = []
        seen = set()
        expected_total = None
        while True:
            data = self._call("memory_get_all", page=page, page_size=PAGE_SIZE, **scope)
            if isinstance(data.get("data"), dict):
                data = {**data, **data["data"]}
                _check_error(data, "memory_get_all")
            batch = _rows(data, ("memories", "promoted_memories", "results", "items", "data"), "memory_get_all")
            pages, total = data.get("total_pages"), data.get("total")
            size = data.get("page_size", PAGE_SIZE)
            if (data.get("page", page) != page or type(size) is not int or size < 1
                    or any(v is not None and (type(v) is not int or v < 0)
                           for v in (pages, total))):
                raise MekoError("Meko memory_get_all returned invalid pagination")
            if expected_total is None:
                expected_total = total
            if total != expected_total:
                raise MekoError("Meko memory_get_all changed during pagination")
            for row in batch:
                memory_id = row.get("id")
                if not isinstance(memory_id, str) or not memory_id or memory_id in seen:
                    raise MekoError("Meko memory_get_all returned a missing or repeated id")
                seen.add(memory_id)
                rows.append(row)
            if pages is not None:
                done = page >= pages
            elif total is not None:
                done = len(rows) >= total
            else:
                done = len(batch) < size
            if done:
                if total is not None and total != len(rows):
                    raise MekoError("Meko memory_get_all returned an incomplete listing")
                return rows
            if not batch:
                raise MekoError("Meko memory_get_all returned an empty intermediate page")
            page += 1

    def _get(self, memory_id: str) -> dict:
        """The listing omits metadata; only a single-record read returns it."""
        if memory_id not in self._rows_by_id:
            row = self._call("memory_get_by_id", memory_id=memory_id)
            if row.get("id") != memory_id:
                raise MekoError("Meko memory_get_by_id returned a different record")
            self._rows_by_id[memory_id] = row
        return self._rows_by_id[memory_id]

    def search(self, query: str, limit: int) -> list[dict]:
        data = self._call("memory_search", query=query, limit=limit)
        return _rows(data, ("results",), "memory_search")

    def add(self, text: str, metadata: dict) -> str:
        data = self._call("memory_add", text=text, agent_id=metadata["ar_author"],
                          metadata=json.dumps(metadata, ensure_ascii=False))
        rows = _rows(data, ("results",), "memory_add")
        if (len(rows) != 1 or str(rows[0].get("event")).upper() != "ADD"
                or rows[0].get("memory") != text):
            raise MekoError("Meko memory_add did not confirm one verbatim addition")
        return required(rows[0].get("id"), "Meko memory_add id")

    def put_evidence(self, text: str) -> str:
        body = text.encode()
        digest = hashlib.sha256(body).hexdigest()
        data = self._call("artifact_put", filename=f"evidence-{digest[:12]}.txt", content_type="text/plain",
                          content_base64=base64.b64encode(body).decode(), agent_id=self.agent)
        if data.get("content_hash") != digest:
            raise MekoError("Meko artifact_put stored different bytes")
        return digest

    def get_evidence(self, digest: str) -> str:
        data = self._call("artifact_get", content_hash=digest, agent_id=self.agent)
        try:
            body = base64.b64decode(data.get("content_base64", ""), validate=True)
            if hashlib.sha256(body).hexdigest() == digest:
                return body.decode()
        except (ValueError, TypeError):
            pass
        raise MekoError("The stored original does not match its fingerprint")

    def documents(self, query: str, limit: int) -> list[dict]:
        """Passages from the datapack knowledge base. Promoted facts answer this search too and are skipped."""
        self._shared_datapack("search the knowledge base")
        data = self._call("knowledgebase_search", query=query, limit=max(limit * 3, 10))
        hits = [hit for hit in _rows(data, ("results",), "knowledgebase_search")
                if not (hit.get("metadata_filters") or {}).get("memory_id")
                and float(hit.get("rerank_score") or 0) >= MIN_PASSAGE_SCORE]
        return [{"document_id": required(hit.get("document_id"), "document id"),
                 "passage": required(hit.get("chunk_text"), "passage")[:PASSAGE_LIMIT],
                 "score": round(float(hit["rerank_score"]), 3)} for hit in hits[:limit]]

    def add_document(self, path: Path) -> dict:
        """Index one of the team's files. Meko hands out a one-time upload form for its storage."""
        self._shared_datapack("add a document")
        content_type = DOCUMENT_TYPES.get(path.suffix.lower())
        if content_type is None:
            raise MekoError(f"Supported documents: {', '.join(DOCUMENT_TYPES)}")
        try:
            body = path.read_bytes()
        except OSError:
            raise MekoError("Cannot read the document") from None
        if not 0 < len(body) <= DOCUMENT_LIMIT:
            raise MekoError(f"A document must be 1 to {DOCUMENT_LIMIT} bytes")
        ticket = self.call("knowledgebase_upload_document", filename=path.name, size=len(body),
                           content_hash=hashlib.sha256(body).hexdigest(),
                           content_head_base64=base64.b64encode(body[:CONTENT_HEAD]).decode())
        key = required(ticket.get("key"), "document key")
        if str(ticket.get("already_uploaded")).lower() != "true":
            self._upload(ticket, path.name, body, content_type)
        for _ in range(INDEX_POLLS):
            status = self.call("knowledgebase_document_status", document_key=key)
            state = status.get("state")
            if state == "completed":
                return {"document": path.name, "state": state}
            if state == "failed":
                raise MekoError("Meko could not index the document")
            time.sleep(INDEX_POLL_SECONDS)
        raise MekoError("The document is uploaded but not indexed yet. Run the command again later")

    def _upload(self, ticket: dict, name: str, body: bytes, content_type: str) -> None:
        url, fields = ticket.get("url"), ticket.get("fields")
        if not isinstance(url, str) or not url.startswith("https://") or not isinstance(fields, dict):
            raise MekoError("Meko returned an invalid upload form")
        boundary = uuid.uuid4().hex
        parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
                 for key, value in fields.items()]
        safe = re.sub(r'["\r\n]', "_", name)
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{safe}"\r\n'
                     f"Content-Type: {content_type}\r\n\r\n".encode() + body + f"\r\n--{boundary}--\r\n".encode())
        # The form carries its own signature. The Meko key must not go to the storage host.
        request = Request(url, b"".join(parts), method="POST",
                          headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                response.read()
        except HTTPError as exc:
            exc.close()
            raise MekoError(f"Document upload failed with HTTP {exc.code}", status=exc.code) from None
        except (OSError, HTTPException):
            raise MekoError("Document upload failed: connection failure") from None

    def _shared_datapack(self, purpose: str = "change the shared zone") -> str:
        if not self._datapack:
            raise MekoError(f"MEKO_DATAPACK_ID is required to {purpose}")
        return self._datapack

    def _in_zone(self, memory_id: str) -> bool:
        return any(row["id"] == memory_id for row in self._list(promoted=True))

    def promote(self, memory_id: str) -> bool:
        """Move a private row to the shared zone. It keeps its id, so a repeat cannot publish it twice."""
        self._shared_datapack()
        data = self._call("memory_promote", memory_ids=[memory_id], agent_id=LEARNINGS_AGENT)
        inserted, updated, missing = (data.get(key) or [] for key in ("inserted_ids", "updated_ids", "not_found_ids"))
        if memory_id in inserted or memory_id in updated:
            return True
        if memory_id in missing:
            # Meko also says "not found" about a row that it has already moved.
            return self._in_zone(memory_id)
        raise MekoError("Meko memory_promote did not confirm the copy")

    def withdraw(self, memory_id: str) -> bool:
        """Delete a row from the shared zone. Only the REST API can do this; MCP has no such tool."""
        query = urlencode({"datapack_id": self._shared_datapack()})
        request = Request(f"{REST}/promoted-memories/{quote(memory_id, safe='')}?{query}", method="DELETE",
                          headers={"Authorization": f"Bearer {self._key}", "Accept": "application/json",
                                   "User-Agent": f"atlas-recall/{__version__}"})
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                reply = json.loads(response.read())
        except HTTPError as exc:
            exc.close()
            if exc.code != 404:
                raise MekoError(f"Meko copy removal failed with HTTP {exc.code}", status=exc.code) from None
            # A 404 can also mean a wrong address, so the listing decides.
            if self._in_zone(memory_id):
                raise MekoError("Meko copy removal failed: the copy is still listed") from None
            return False
        except (OSError, HTTPException, ValueError):
            raise MekoError("Meko copy removal transport or response error") from None
        data = reply.get("data") if isinstance(reply, dict) else None
        if not isinstance(data, dict) or data.get("deleted") is not True:
            raise MekoError("Meko did not confirm the copy removal")
        return True

    def delete(self, memory_id: str, author: str) -> None:
        data = self._call("memory_delete_by_id", memory_id=memory_id, agent_id=author)
        if "deleted" in data:
            if data["deleted"] is True or data["deleted"] == memory_id:
                return
            raise MekoError("Meko memory_delete_by_id did not confirm the requested id")
        if not (data.get("success") is True or data.get("ok") is True
                or data.get("status") in ("success", "deleted", "ok")
                or re.fullmatch(r"(?:memory )?deleted(?: successfully)?[.!]?",
                                str(data.get("message", "")).strip(), re.IGNORECASE)):
            raise MekoError("Meko memory_delete_by_id did not confirm deletion")
