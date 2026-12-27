# Agent Sessions: agent guide

## Architecture

`server.py` serves the board, JSON API, and CLI from this repository root.
It reads local Grok, Codex, and Agy stores, optionally overridden by `GROK_HOME`,
`CODEX_HOME`, and `AGY_HOME`. Local-only operation is the default.

An optional SSH peer is enabled by `AGENT_SESSIONS_PEER_DEST`.
`AGENT_SESSIONS_PEER_NAME` sets its display name; `AGENT_SESSIONS_PEER_KEY`
selects an optional key; `AGENT_SESSIONS_PEER_SCRIPT` selects the remote script
(default `~/agent-sessions/server.py`). `AGENT_SESSIONS_HOME_URL` supplies the
optional header link. Resume commands run on the owning host. Use `no_peer=true`
or CLI `--no-peer` to avoid peer collection and lookup waits.

Optional local config is `~/.config/agent-sessions/config.json`
(`AGENT_SESSIONS_CONFIG` overrides the path). `consolidate` lists absolute
directory prefixes or globs such as `/tmp/team-swarm*`. Matching rows gain a
`group` label, the pattern's literal prefix, and share one directory group.
`cwd` and `resume` stay on the real directory. A missing file leaves rows
unchanged. Recent consolidated groups start collapsed on the board.

## HTTP API

### Discovery

`GET /api/schema` returns machine-readable endpoint, parameter, response, and
CLI contracts. Consult it for exact item and transcript shapes. Invalid session
filters return HTTP 400 with an `error`.

### List sessions

`GET /api/sessions` without parameters returns the board snapshot, including
`open`, `recent`, `hosts`, `local_host`, `home_url`, `total_open`, and
`total_recent`. `local_host` identifies this server's host; `home_url` is the
configured optional header URL (empty when unset). Peer collection failures
remain visible through `peers_error`.

| Parameter | Meaning |
| --- | --- |
| `no_peer=1\|true` | Collect only local sessions. |
| `cli=grok,codex,agy` | Include selected comma-separated tools. |
| `host=<hostname>` | Filter by owning host. |
| `machine=desktop\|laptop\|both` | `desktop` matches `local_host`; `laptop` matches the configured peer name or a hostname containing `laptop`; `both` includes both. These names are compatibility labels. |
| `q=<substring>` | Case-insensitive search across `title`, `cwd`, `you_asked`, `last_turn`, `recap`, `model`, `id`, `host`, `cli`, and the Grok search index (`session_docs.content`). |
| `cwd=<substring>` | Case-insensitive working-directory filter. |
| `older_than_days=<float>` | Inclusive minimum age in days. |
| `newer_than_days=<float>` | Inclusive maximum age in days. |
| `kind=open\|recent\|all` | Default `all`; `open` empties `recent`, and `recent` empties `open`. |
| `limit=<int>` | Maximum rows per list. |
| `offset=<int>` | Rows skipped independently in each list before the limit. |

Filters combine. Ages must be finite and non-negative; pagination values must
be non-negative integers. Age uses `updated_at`, falling back to `opened_at`.
Rows without a parseable timestamp are excluded when an age filter is supplied.
Totals count matching rows before pagination. `hosts` reflects returned rows;
`local_host` and `home_url` survive filtering.

Example: `/api/sessions?no_peer=true&cli=codex&q=project&kind=recent&limit=10&offset=0`.

### Inspect a transcript

`GET /api/grok-corpus` returns `{rev, texts, complete}`. `texts` maps a Grok
session id to indexed chat text. The board fetches it when `grok_search_rev`
on `GET /api/sessions` changes, so the search box can see chat text without
putting that text on every refresh. Untitled Grok sessions are listed.

`GET /api/sessions/<cli>/<id>` returns a normalized transcript for `grok`,
`codex`, or `agy`. `max_turns` and `max_chars` bound output. `no_peer=true`
disables peer lookup; otherwise a local miss can fall back to the SSH peer.
Use the schema for the normalized response fields and supported bounds.

### Delete and rename

`POST /api/delete` takes a session `id`, `cli`, and owning `host` when routing
to another machine. It deletes only closed sessions. Agy deletion invokes
`agy conversations clean --yes <id>` on the owning host. When that CLI reports
the conversation is already gone, Agy delete still purges the leftover
`conversation_summaries` row so ghost board entries clear. Listing skips Agy
summary rows that have no `conversations/<id>.db` file and are not live.

`POST /api/rename` takes a Grok session `id`, new `title`, and owning `host`
when needed. Rename is Grok-only.

`POST /api/delete-bulk` accepts an explicit `items` selection (session `id`,
`cli`, and `host`) or a `filter` object using the list filters above. Always
preview a filter-driven deletion:

```json
{"filter":{"cli":"codex","older_than_days":30},"dryRun":true,"refresh":false}
```

Both `dryRun` and `dry_run` request a preview without deleting anything.
The preview response and discovery contract use `would_delete_count`.
Review the preview before submitting with dry run disabled. Bulk operations
continue after individual failures; inspect per-item results. A session whose
process is still running is never eligible for deletion, including through
filters or peers. A row that remains under Open only because the process has
already exited may be deleted.

All three mutation endpoints accept `refresh: false` to skip refreshed board
collection. Omitting it preserves normal refresh behavior. Fetch
`GET /api/sessions` separately when a new board snapshot is needed. Consult
`GET /api/schema` for complete mutation request and result shapes.

## CLI

Run commands from the repository root. JSON listing and inspection do not start
the web server:

```sh
python3 server.py --dump --no-peer
python3 server.py --dump --cli codex --q project --cwd-filter /work --older-than-days 7 --newer-than-days 30 --limit 10 --no-peer
python3 server.py --inspect <id> --cli codex --max-turns 20 --max-chars 12000 --no-peer
python3 server.py --delete <id> --cli agy
python3 server.py --delete <id> --cli codex
python3 server.py --delete <id> --cli grok
python3 server.py --rename <id> --title "<title>"
python3 server.py --port 8791 --no-open
```

`--dump` supports `--q`, `--cwd-filter`, `--older-than-days`,
`--newer-than-days`, and `--limit`. `--cli` selects `grok`, `codex`, or `agy`.
`--inspect` supports `--cli`, `--max-turns`, `--max-chars`, and `--no-peer`.
Run mutations on the owning machine. Rename remains Grok-only. `--port`
selects the listener port; `--no-open` suppresses automatic browser opening.

## Safety and UI invariants

- Never delete a session whose process is still running, including through bulk filters or peer calls. A Grok row still listed as open after that process has exited may be deleted.
- Grok delete requires `grok sessions delete` to succeed while the directory remains. It then drops the search-index row, matching `prompt_history.jsonl` lines, and `memory-v2` files named `<id>__*`. Do not rewrite `~/.grok/logs/unified.jsonl`.
- Agy listing ignores `conversation_summaries` rows without a matching `conversations/<id>.db` unless the process is live. Agy delete purges that summary row after a successful clean, and also when the CLI reports the conversation is not found.
- Validate session IDs with `SID_RE`. Use `resolve()` containment checks for
  static assets and Grok/Agy paths; reject traversal and symlink escapes.
- Bind only to `127.0.0.1`. Mutation POSTs must use the same host and port that served the page, including a reverse proxy in front of loopback. Reject a browser `Origin` for any other site.
- Keep `static/*` at 0 `999px` occurrences and 0 non-ASCII bytes.
- Keep API additions backward-compatible. Preserve local-only defaults and
  keep credentials and machine-specific configuration outside the repository.
- Verify mutations only with dry runs or disposable closed fixtures.

## Verification

From the repository root:

```sh
python3 -m py_compile server.py
node --check static/app.js
python3 test_grok_search.py
python3 - <<'PY'
from pathlib import Path
files = [p for p in Path('static').rglob('*') if p.is_file()]
pills = sum(p.read_bytes().count(b'999px') for p in files)
non_ascii = sum(sum(byte > 127 for byte in p.read_bytes()) for p in files)
print(f'999px occurrences: {pills}; non-ASCII bytes: {non_ascii}')
assert pills == 0
assert non_ascii == 0
PY
```

With an existing service running on the quickstart port:

```sh
curl --fail --silent --show-error http://127.0.0.1:8791/api/schema
curl --fail --silent --show-error 'http://127.0.0.1:8791/api/sessions?no_peer=true&kind=recent&limit=1'
python3 server.py --dump --no-peer --limit 1
```

Confirm discovery documents `would_delete_count` and the list includes
`local_host`, `home_url`, `total_open`, and `total_recent`. Never delete a real
session as a verification check.
