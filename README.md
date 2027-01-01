# Agent Sessions

A lightweight local board for open and recent **Grok**, **Codex**, and **Agy**
CLI sessions — built to find, resume, and **clean up stale sessions in bulk**
(by age such as `>7d` / `>30d`, untitled/small chats, directory, or drag-select)
with two-step confirmation in the UI and `dryRun` previews in the REST API.
Zero external dependencies (Python 3 stdlib + vanilla HTML/CSS/JS),
single-machine by default, with an optional SSH peer for a second computer and a
compact REST API for agent automation.

## Quickstart

![Agent Sessions dark mode overview](assets/overview-dark.png)

With Python 3 installed, run from the repository root:

```sh
python3 server.py --no-open
```

The server binds only to `127.0.0.1` and prints its local URL
(`http://127.0.0.1:<port>/`). Pass `--port <port>` to choose a specific port.

Session tools must be installed to resume their sessions. Run a card's resume
command on the machine that owns it: `grok --resume`, `codex resume`, or
`agy --conversation`.

## Optional configuration

Set environment variables before starting the server. No SSH peer is contacted
unless `AGENT_SESSIONS_PEER_DEST` is configured.

| Variable | Purpose |
| --- | --- |
| `AGENT_SESSIONS_PEER_DEST` | SSH destination, such as `user@peer-host`. Unset means local-only mode. |
| `AGENT_SESSIONS_PEER_NAME` | Peer display name; defaults to the destination's host portion. |
| `AGENT_SESSIONS_PEER_KEY` | Optional SSH private key file. An unavailable configured key disables peer collection. |
| `AGENT_SESSIONS_PEER_SCRIPT` | Remote script path; defaults to `~/agent-sessions/server.py`. |
| `AGENT_SESSIONS_HOME_URL` | Optional HTTP(S) URL for the header Home link; otherwise the link is hidden. |
| `GROK_HOME` | Override the Grok session-store directory. |
| `CODEX_HOME` | Override the Codex session-store directory. |
| `AGY_HOME` | Override the Agy session-store directory. |
| `AGENT_SESSIONS_CONFIG` | Override the local config file path. |

Machine-specific options stay out of the repository. The default file is
`~/.config/agent-sessions/config.json`. A missing file changes nothing.

`consolidate` is a list of absolute directory prefixes or globs. Matching
sessions remain separate cards. Their real working directory and resume
command stay intact, and they share one directory group. The group name is
the pattern up to the first glob character, without a trailing slash. Recent
consolidated groups start collapsed so a crowd of worktrees does not push
other projects down the board.

```json
{
  "consolidate": ["/tmp/team-swarm*"]
}
```

The peer needs Python 3, a copy of `server.py`, and access to its own session
stores. Configure SSH access separately; private keys and credentials do not
belong in the repository. Use `--no-peer` for local-only CLI reads.

## Run with systemd

Copy [agent-sessions.service.example](agent-sessions.service.example) to your
user systemd unit directory as `agent-sessions.service`. Edit `WorkingDirectory`
and `ExecStart` to match your checkout and uncomment any desired environment
settings in the unit. Then run:

```sh
systemctl --user daemon-reload
systemctl --user enable --now agent-sessions.service
systemctl --user status agent-sessions.service
```

If you access the board from another device, put it behind your own private
reverse proxy or VPN (such as Tailscale Serve) rather than exposing it publicly.

## Board controls

The Grok, Codex, and Agy buttons toggle tools; at least one remains enabled.
The browser remembers the selection, which can also be shared with
`?cli=grok,codex`. Machine buttons filter local and peer sessions.

Search, sorting, grouping, age, custom days-old, and density settings are saved
in the browser and URL:

- `q`: search place, title, tool, ask, or Grok chat text.
- `sort`: `newest` (default), `oldest`, `messages`, or `title`.
- `group`: `directory` (default) or `flat`.
- `age`: `all` (default), `today`, `7d`, `30d`, or `old` (older than 30 days).
- `days` / `daysOp`: custom numeric days-old filter (`older` for `>= N` days, `newer` for `<= N` days).
- `density`: `comfortable` (default) or `compact`.

The sticky navigation jumps to Open now, Recent, hosts, and project groups.
Directory groups collapse; Expand all and Collapse all apply to the current
view. Top returns to the page start. The theme control switches between light
and dark mode.

Keyboard shortcuts (outside a text field):

- `/`: focus search
- `j` / `k`: move between cards
- `Enter`: expand or collapse the focused card
- `c`: copy the focused card's resume command
- `x`: toggle selection on the focused closed card
- `a`: select all visible closed cards
- `Esc`: clear search, selection, rename, or armed delete

## Selection, bulk actions, and rename

![Compact density with floating bulk-action dock](assets/bulk-select-compact.png)

Only closed sessions can be deleted. Selection supports:

- Individual checkboxes
- **Mouse drag multi-select** across closed checkboxes (or rows in Select mode)
- **Shift-click** range selection
- **Per-directory group checkboxes**
- Quick presets: `All visible`, `>7d`, `>30d`, `Small/Untitled`, `Invert`, and `Clear`

From the bottom bulk dock, copy resume commands for all selected sessions or
delete them with a two-step confirmation (`Delete N selected` -> `Confirm delete
N forever`). Bulk deletion continues after individual failures and reports the
result summary. Grok sessions can also be renamed from their cards.

Run CLI mutations on the machine that owns the session:

```sh
python3 server.py --delete <id> --cli grok
python3 server.py --delete <id> --cli codex
python3 server.py --delete <id> --cli agy
python3 server.py --rename <id> --title "<title>"
```

Agy deletion invokes `agy conversations clean --yes <id>`. Rename is Grok-only.
Grok delete runs `grok sessions delete`. If that command fails and the session
directory is still there, the board leaves the session in place. After the
directory is gone, the board also removes that session's search-index row, its
lines in `prompt_history.jsonl`, and memory files whose names start with
`<id>__`. It does not rewrite `~/.grok/logs/unified.jsonl`.

## Agent API and CLI

[AGENTS.md](AGENTS.md) documents API contracts, flags, safety rules, and
verification.

- `GET /api/schema`: machine-readable endpoint and CLI discovery.
- `GET /api/sessions`: search, tool/host/age filters, `no_peer=1`, and independent pagination of open and recent lists with `total_open` and `total_recent`.
- `GET /api/sessions/<cli>/<id>`: bounded `{role, text}` transcript extraction across Grok, Codex, and Agy.
- `POST /api/delete`, `POST /api/rename`, and `POST /api/delete-bulk`: support `refresh: false` for fast mutations. Preview filter-based bulk deletion with `dryRun: true` (or `dry_run: true`); the preview count is `would_delete_count`.

```sh
python3 server.py --dump --no-peer --limit 10
python3 server.py --dump --cli codex --q project --older-than-days 7 --no-peer
python3 server.py --inspect <id> --cli codex --max-turns 20 --max-chars 12000 --no-peer
```

## Related tools

- [port-checkout](https://github.com/aeligeti/port-checkout) — localhost port lease manager & `PreToolUse` agent guard hook
- [token-budget](https://github.com/aeligeti/token-budget) — local AI token budget, credits & 5-hour/weekly quota tracker for Grok, Codex, and Antigravity

## License

![Agent Sessions light mode overview](assets/overview-light.png)

Released under the [MIT + NO CLAUDE License (MITNC-1.0)](LICENSE) (`SPDX-License-Identifier: LicenseRef-MITNC-1.0`).
