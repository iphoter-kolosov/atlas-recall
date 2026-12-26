# Atlas Recall

Atlas Recall is a Python 3.11+ stdio MCP server for coding agents that use one
Meko account. It keeps a current answer per subject, tracks revisions and sends
disagreements to a human. Meko holds all durable state. The runtime has no
third-party dependencies.

**Tool swap, end to end** (26 December 2026, `demo/video/live.py`): the team's error format changed; Claude Code saved the new rule, a human approved it, and Codex, asked only to implement `handle_not_found` "following our API standard", recalled the rule with its author and approver and wrote the function with `title`, `status` and `trace_id`. Before approval the new rule is invisible to other agents.

## Why resolve search results?

On 23 December 2026, Meko stored both “ads are run by Agency North” and
“contract terminated, ads are run in-house” verbatim.
For `who runs Orion ads`, the obsolete agency answer ranked first with a raw
similarity of **0.73**. The correction scored lower.

Atlas uses search to rank **subjects**. It then reads the inventory and returns
the current version visible to the caller. A hit for a deleted version can still
resolve to the right answer. Unmarked Meko memories supply neither facts nor keys.

## Measured

20 synthetic cases where a fact later changes; question asked once, first answer counted (`demo/bench.py`, live Meko, 23.12.2026).

| First answer | Meko search alone | With Atlas Recall |
| --- | --- | --- |
| Current fact | 5 / 20 | 20 / 20 |
| Outdated fact | 11 / 20 | 0 / 20 |
| Fact about another project | 4 / 20 | 0 / 20 |

Read it honestly: the first run gave 15 / 20 current, 0 outdated, 5 about a look-alike project (`demo/bench-results-run1.json`).
We then made an exactly named project outrank look-alikes and re-ran the same cases, so the second run is not a blind test.

**Unseen cases** (24 December 2026, written by another model, ranking rules frozen; `demo/bench_blind.py`): current fact first in 37/40 English and 37/40 Russian cases against 18/40 and 20/40 for search alone; outdated fact 0 against 18 and 17. Atlas receives a subject key with each fact, search does not.

**Tokens and latency** (25 December 2026, same 40 cases, one model; `demo/bench_cost.py`): right answers 40 with the whole journal in the prompt, 36 with Meko search, 40 with Atlas; median memory tokens 2298, 1318, 522; median lookup none, 1.0 s, 1.7 s. A cold start reads every record: 8 s for 40 records.

**Real agents** (26 December 2026, `demo/agent_bench.py`): headless Claude Code (Haiku and Sonnet) wrote code for 8 changed team standards. Current standard followed: 5/16 with no memory, 16/16 with Meko search or Atlas when notes are dated; with undated notes 14/16 with search and 16/16 with Atlas. Small sample.

**Live demo:** <https://iphoter-kolosov.github.io/atlas-recall/> (also `demo/stand/index.html`; a replay of a recorded live run; `demo/record.py` re-records it, `demo/stand/build.py` rebuilds the page).

## Install

Clone the repository:

```sh
git clone https://github.com/iphoter-kolosov/atlas-recall.git
cd atlas-recall
```

From the checkout, create an editable installation so the server can locate the
project directory even when a client launches it from a different repository.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/atlas-recall --help
```

Supply `MEKO_API_KEY` through the process environment. If absent, the editable
installation looks for a `MEKO_API_KEY=...` line in a local `.env` beside
`pyproject.toml`. Keep credentials out of tracked files and client configs.
Use the same account and default datapack for the agents and human reviewer.
Assign a stable, distinct `ATLAS_RECALL_AGENT` to each client and repository.
The server requires this environment variable and accepts no identity argument.

Use the absolute path of the installed executable in the examples below.
Replace `myrepo` with the repository name. Merge the entry into any existing
client configuration. You can also launch `python3 -m atlas_recall.server`
from this directory. The server communicates over stdin and stdout.

### Claude Code

Add the following entry in the project's `.mcp.json`.

```json
{
  "mcpServers": {
    "atlas-recall": {
      "type": "stdio",
      "command": "/absolute/path/atlas-recall/.venv/bin/atlas-recall",
      "args": ["serve"],
      "env": { "ATLAS_RECALL_AGENT": "claude_code:myrepo" }
    }
  }
}
```

### Codex

Add this server to the repository's `.codex/config.toml` in a trusted project
or to the user's `~/.codex/config.toml`.

```toml
[mcp_servers.atlas-recall]
command = "/absolute/path/atlas-recall/.venv/bin/atlas-recall"
args = ["serve"]
env_vars = ["MEKO_API_KEY"]
env = { ATLAS_RECALL_AGENT = "codex:myrepo" }
```

In non-interactive runs (`codex exec`) Codex rejects MCP tools that are not approved. Allow them with
`default_tools_approval_mode = "approve"` in the server entry, only for a server you trust.

### Gemini CLI

Add the server to `.gemini/settings.json`.

```json
{
  "mcpServers": {
    "atlas-recall": {
      "command": "/absolute/path/atlas-recall/.venv/bin/atlas-recall",
      "args": ["serve"],
      "env": { "ATLAS_RECALL_AGENT": "gemini_cli:myrepo" }
    }
  }
}
```

Restart the client and check that it lists the four tools below. Discovery
does not contact Meko. Calling `subjects()` reads the inventory without
spending a semantic search.

## Agent workflow

1. Call `subjects()` to find existing keys. The response includes visible keys,
   provenance and open conflict warnings. Reuse a lowercase `area:thing` key
   such as `orion:ads`. Each part begins with a letter, digit or underscore and
   may contain dots, slashes and hyphens.
2. Call `remember(subject, fact, source, observed?)`. Supply a real source
   reference and a calendar date in `YYYY-MM-DD` form. The default is today in UTC.
3. Call `recall(query, limit=5)` for current visible records in relevance order. Earlier versions are left out to save tokens.
   Check `conflicts` before acting. A disputed subject can have a warning and
   no visible answer yet.
4. Use `history(subject)` to read the visible record and up to ten earlier
   versions, oldest first. A missing or invisible record yields `record: null`.

For example, the arguments for a correction might be

```json
{
  "subject": "orion:ads",
  "fact": "Orion runs its ads in-house.",
  "source": "Orion termination notice, section 2",
  "observed": "2026-12-23"
}
```

| Outcome | Effect |
| --- | --- |
| `stored` | A new fact is private to its author. |
| `already_known` | A visible fact matches after Unicode case folding and collapsing whitespace. No write occurs. |
| `superseded` | An equal-date or newer correction from the author archives its predecessor and becomes private. Others keep seeing the last shared version. |
| `stale_rejected` | An older observation cannot replace the active record. No write occurs. |
| `conflict` | A different author's disagreement is queued for review. The previous answer stays active. |

Each record includes its id, subject, fact, author, source, observation date,
status, reviewer and visible history. Archived entries carry a UTC replacement
time and the previous reviewer, if any. This lets Atlas keep earlier private
drafts hidden when their successor is approved. A conflict discloses the subject
and authors to everyone. Only the challenger and the reviewer can read the
disputed text and its source. Revising a challenge keeps it under review.

## Human review

Run these commands in the activated environment. The review commands need the
same Meko credentials. They do not require an agent identity.

```sh
atlas-recall pending
atlas-recall approve '<id>' --by "Sam"
atlas-recall reject '<id>'
```

Replace `<id>` with the pending memory id. Review the `replaces` list before
approving. Approval creates one shared record under the original author and
folds the previous shared version and any displaced private draft into history.
Other open challenges stay pending. The reviewer defaults to `human`. Rejection
deletes only the selected pending record. Shared and unrelated memories cannot
be targeted by either command. Record ids change on replacement.

**Originals.** `remember` accepts `evidence`, the passage that supports the fact (up to 200 KB). It is stored as a Meko artifact
before the fact, and the record keeps its SHA-256. `atlas-recall pending` shows the passage next to the fact, or says that it is
missing or altered. Everyone on the Meko account can read artifacts, so leave out secrets. Rejecting a fact does not delete its artifact.

**Decision traces.** With `ATLAS_RECALL_TRACES=1`, every decision (stored, superseded, conflict, stale, approved, rejected)
is written as a turn in a Meko conversation, one conversation per subject. `atlas-recall why <subject>` reads the chain back:
who, when, which record, and which rule decided. A trace never holds the fact or its source, because turns are readable by
everyone on the account. If Meko loses a trace, the decision still stands and a warning goes to stderr. Meko shows a new turn
a few seconds after accepting it. Off by default: the free tier has a lifetime limit on turns. `python3 -m demo.live_ledger`
checks this against real Meko in a scratch datapack (`MEKO_DATAPACK_ID`). Meko may extract its own memories from turns; those carry no
Atlas metadata, so Atlas ignores them, but they count towards the quota.

**Shared copies.** With `ATLAS_RECALL_LEARNINGS=1` and `MEKO_DATAPACK_ID`, approving a fact also promotes a clean copy to the
datapack's shared zone (`memory_promote`), where agents of other members find it with `knowledgebase_search`, without Atlas. The copy
holds the subject, the fact, its date and the reviewer's name, and the record keeps the id of the copy. Drafts, disputed texts, sources
and history are never promoted. Approving a newer version withdraws the previous copy, even with the switch off.

Meko has no transaction for this, so the order is fixed and nothing is shared before the approval is stored.

| Step | If it fails |
| --- | --- |
| 1. Add a private copy | The approval goes on without a copy and warns. |
| 2. Store the approved record, which names the copy | The approval fails, nothing is shared, the private copy is removed. |
| 3. Withdraw the previous copy | Old and new copies are both shared until the removal is repeated. The record keeps the old id. |
| 4. Promote the new copy | The fact is not shared yet. The copy stays private under its id. |

Steps 3 and 4 are tried three times, then the reviewer gets a warning and the approval stands. `atlas-recall share <subject>` finishes the
work. It repeats by id, so it makes no second copy. It also shares a fact approved before the switch was on. If the command is killed
between steps, no warning is printed; `share` or the next approval of the subject finishes the work.

Checked on 25 December 2026 against real Meko in a scratch datapack (`python3 -m demo.live_learnings`): sharing a fact approved before the
switch, replacement, failures of steps 2, 3 and 4 with their repair by `share`, one record in `recall`, `history` and `subjects` beside a
private and a shared copy, and a knowledge base search that finds only the new version. The failures were simulated in the client; Meko
itself did not fail during the run. A failure of step 1 is checked only with the in-memory store. Reading from a second Meko account
and a shared zone of more than 100 rows were not checked.

Limits: per the Meko documentation, only an owner or maintainer of the datapack can promote. Each approval writes one more record.
Everyone in the datapack can read a copy. Atlas has no command to withdraw the copy of a fact that is still approved; delete it in the Meko portal.
MCP has no tool to delete a promoted memory, so Atlas uses the REST API for that one call.

**Team documents.** `atlas-recall add-document <file>` (`.md`, `.txt`, `.pdf`, up to 2 MB) puts a file into the
datapack knowledge base. With `ATLAS_RECALL_DOCS=1` and `MEKO_DATAPACK_ID`, `atlas-recall pending` shows up to two matching passages
beside each pending fact, so the reviewer can check a claim against the contract or the release checklist. The passages inform; they
never approve or reject. Meko returns its nearest passages for any query, so Atlas drops those with a rerank score below 0.5 (on
25 December 2026 matching passages scored 1.0 and unrelated ones 0.0, on two synthetic files; a larger corpus is not measured).
Each pending fact costs one knowledge base search. `python3 -m demo.live_documents` checks this against real Meko.

**Trust boundary.** Approval is available only through the human CLI. Meko
search is cross-agent within the account, and the underlying rows include
private facts and history. Atlas enforces visibility in its own responses.
An agent with direct Meko access, shell access to the reviewer environment or
control over its configured identity can bypass those rules. Restrict such
access separately. CLI review output and MCP replies can contain sensitive
facts. Atlas does not log facts, keys or raw upstream errors.

## Storage and limits

- Atlas uses the default datapack. Creating a datapack returned `INTERNAL_ERROR`
  on the measured FREE plan, which allowed **1,000 memory searches** and
  **10,000 records**. Meko conversations group calls for tracing. They do not
  scope the inventory. Listing uses `mine=true` to stay within the one account
  across all its agent identities.
- Each recall performs one search, requesting at least 20 candidates to allow
  for duplicates, hidden records and unrelated hits. It can return fewer than
  the requested limit. Subjects absent from the ranked hits require direct
  lookup with `history`. Atlas does not repair different keys for the same topic.
- Subject lookup scans `memory_get_all` in pages of 100. At 10,000 rows that
  costs 100 listing calls. The client checks page numbers, repeated ids and
  advertised totals. The supplied tool schemas describe pagination but omit
  the output schema. The client accepts row arrays under `memories`, `results`,
  `items` or `data` and fails on unknown layouts.
- Metadata is immutable. Atlas adds a new row and checks its id, event and text
  before deleting the old row. Replacement needs one free slot. Meko provides
  no transaction across those requests. Serialize edits to a subject across
  processes. After a timeout or cleanup error, inspect the inventory and
  `pending` before retrying. Duplicate active rows in one lane raise an error.
  Atlas never automatically repeats an add. It repeats deletions and promotions,
  because each names one id.

## Demo and offline tests

`python3 -m demo.seed` writes **synthetic data to real Meko** under
`atlas-demo:moon-orchard-ads`. Use a disposable account. The demo creates a
draft, a correction and a competing claim, prints their outcomes and ids,
and leaves approval to the reviewer. Reject the remaining demo ids to clean up
an unapproved run.

Run the offline modules from the checkout with Python's built-in test runner.

```sh
python3 -m unittest discover -s tests -t .
```

The tests use an in-memory store and scripted HTTP responses. The stdio
discovery test starts a separate server process with isolated synthetic
configuration. Tests need no credentials and make no network calls.

## License

MIT, see [LICENSE](LICENSE).
