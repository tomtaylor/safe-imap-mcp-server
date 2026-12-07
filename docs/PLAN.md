# safe-imap-mcp-server: Design

A stdio MCP server, written in Python, that gives an agent **read-only** access to **one folder** of an IMAP mailbox. The folder is chosen at startup with `--folder`. Everything outside it is invisible: it can't be listed, searched, fetched or referred to.

## 1. Goals and non-goals

**Goals**
- Read-only tools for monitoring a folder: list, poll for new mail, search, read, and get attachments.
- Scope enforced structurally, so no code path can reach another folder.
- Configured through CLI args or env vars. Packaged with `uv`.

**Non-goals**
- Any write operation: flags, moves, deletes, drafts, sending.
- Visibility rules based on headers (delivered-to, sender, subject). These were removed in favour of a folder filled by your own server-side filters (see decision 15).
- OAuth2. Password / app-password auth only.
- IMAP IDLE / push. Monitoring works by cursor-based polling.

## 2. Threat model

| Actor | Capability | Defence |
|---|---|---|
| The agent (possibly prompt-injected) | Calls any exposed tool with any arguments, including forged IDs, page tokens and cursors | The mailbox adapter is bound to the configured folder when it's created and has no way to open another. IDs, page tokens and cursors contain no folder name, so a forged one can only name a UID in the configured folder. No tool accepts a folder argument. |
| An external sender | Sets any header | Headers don't decide visibility; only the folder does. The folder is as trustworthy as whatever files mail into it (you, or server-side filters). |
| Email content | Prompt injection in bodies and attachments | Content is returned with clear "untrusted email content" framing. Tool descriptions warn the agent. Size caps apply. |
| Malicious attachments | Zip bombs, malformed PDFs, path traversal in filenames | Size limits before parsing, extraction timeouts in a separate process, server-generated filenames, and no use of attacker-supplied paths. |

## 3. Configuration

Each option takes a CLI flag or an env var; the CLI wins. Giving an option twice is an error.

| CLI | Env | Notes |
|---|---|---|
| `--host` | `SAFE_IMAP_HOST` | Required |
| `--port` | `SAFE_IMAP_PORT` | Default 993 |
| `--security` | `SAFE_IMAP_SECURITY` | `tls` (default) or `starttls`. Plaintext is not supported. |
| `--username` | `SAFE_IMAP_USERNAME` | Required |
| `--password-file` | `SAFE_IMAP_PASSWORD` / `SAFE_IMAP_PASSWORD_FILE` | No `--password` flag, so the password never appears in `ps`. |
| `--folder` | `SAFE_IMAP_FOLDER` | Required. The only folder the agent can see. |
| `--attachment-dir` | `SAFE_IMAP_ATTACHMENT_DIR` | Host path. **`save_attachment` is only registered when this is set.** |
| `--attachment-agent-dir` | `SAFE_IMAP_ATTACHMENT_AGENT_DIR` | The path the agent sees for the same directory. Defaults to `--attachment-dir`. |
| `--max-attachment-bytes` | `SAFE_IMAP_MAX_ATTACHMENT_BYTES` | Default 25 MB, for both saving and extraction |
| `--allow-raw-html` | `SAFE_IMAP_ALLOW_RAW_HTML` | Default off. When set, `get_message` gets a `format` parameter that can return raw HTML bodies. |
| `--max-message-bytes` | `SAFE_IMAP_MAX_MESSAGE_BYTES` | Default 50 MB. Bigger messages' bodies aren't downloaded. |
| `--max-body-chars` | `SAFE_IMAP_MAX_BODY_CHARS` | Default 50,000 |
| `--log-level` | `SAFE_IMAP_LOG_LEVEL` | Logs go to stderr only, because stdout carries MCP traffic |

**Startup validation:** refuse to start without a folder; log in and refuse to start (exit 2) if the folder doesn't exist, since that's almost always a typo; if `--attachment-dir` is set, check that it exists and is writable.

## 4. Folder scoping

- `connect()` returns an `ImapClientMailbox` bound to `config.folder`. Its `examine()` takes no argument and always opens that folder. `list_folders` doesn't exist.
- `ReadOnlyMailbox` is the only interface the rest of the server uses, so no other module can name a folder either.
- IDs, page tokens and cursors are base64url JSON `[kind, uidvalidity, uid]`, where kind is `m` (message), `p` (page) or `c` (cursor). A token of one kind is rejected as another. Every use re-examines the folder and checks UIDVALIDITY, so stale IDs return `message not found`, exactly like nonexistent and malformed ones.
- A server may give two folders the same UIDVALIDITY, so an ID forged from another folder's UID may name a message in the configured folder. That message was already visible, so nothing leaks.

## 5. Read-only enforcement

- The folder is opened with `EXAMINE` (`select_folder(readonly=True)`), never `SELECT`.
- All fetches use `BODY.PEEK[...]`, so `\Seen` is never set.
- The IMAP library sits behind `ReadOnlyMailbox`, which exposes only `examine`, `search`, `fetch_headers`, `fetch_sizes`, `fetch_message`, `noop` and `close`.
- Tests assert that only read-only client methods are called, on the configured folder only, using a recording client. An integration test compares flags in every folder before and after exercising every tool.

## 6. MCP tools

| Tool | Args | Returns |
|---|---|---|
| `list_messages` | `since?` (date), `limit` (default 20, max 100), `page_token?` | Newest-first (highest UID first) summaries: `id`, `received_at` (server time, trustworthy), `date` (sender-claimed), `sender`, `to`, `cc`, `subject`. |
| `check_new_messages` | `cursor?`, `limit` (default 50, max 100) | Messages newer than the cursor, oldest first, plus a new cursor and `has_more`. Without a cursor, it returns a baseline cursor and no messages. If UIDVALIDITY changes, the old cursor's UID is meaningless, so delivery restarts from the oldest message in the folder (batched as usual) with `reset` set on the first batch: already-seen mail may repeat, but none is skipped. |
| `search_messages` | `text?`, `sender?`, `subject?`, `since?`, `before?`, `limit`, `page_token?` | Same summaries. Criteria follow the UID range in `SEARCH`, so they can only narrow it. |
| `get_message` | `id`, plus `format` (`text`\|`html`) **only when `--allow-raw-html` is set** | Key headers, the body as text (truncated to `--max-body-chars`), `body_unavailable_reason` when the message exceeds `--max-message-bytes`, and an attachment list. |
| `get_attachment_text` | `id`, `attachment_id`, `max_chars?` | Extracted text for supported types (see §7). |
| `save_attachment` | `id`, `attachment_id` | **Only registered when `--attachment-dir` is set.** Writes the decoded file and returns its agent-visible path. |

`attachment_id` is the IMAP part number of an attachment listed by `get_message`. Only listed attachments can be fetched. Read/unread state is never shown.

## 7. Attachments

**Text extraction**, chosen by content type with the filename extension as a fallback: PDF (`pypdf`), DOCX (`python-docx`), XLSX (`openpyxl`, one CSV block per sheet), HTML (`html-text`), and plain text, CSV, JSON and Markdown (declared charset, falling back to `charset-normalizer`).

Safety:
- The whole message must be within `--max-message-bytes`, then the decoded part within `--max-attachment-bytes`.
- DOCX and XLSX are rejected when their declared uncompressed size exceeds 100 MB or 10,000 entries.
- Extraction runs in a separate `spawn`ed process that's killed after 30s. Its stdout is redirected to stderr at the file-descriptor level. Errors reach the agent only as generic messages.

**Saving:** names are `<sha256(message id)[:12]>-<part>-<ASCII-sanitised filename>`, created with mode 0600 via a temp file and a hard link. Nothing is overwritten; a symlink at the target is refused.

## 8. Architecture

```
src/safe_imap_mcp_server/
  cli.py           # entry point: load config, configure logging, run server
  config.py        # CLI and env parsing, validation -> frozen Config dataclass
  mailbox.py       # ReadOnlyMailbox protocol and errors
  imap_adapter.py  # ReadOnlyMailbox over imapclient, bound to one folder
  reconnect.py     # reconnect with backoff; aborts on UIDVALIDITY change
  ids.py           # opaque [kind, uidvalidity, uid] tokens
  index.py         # listing, pagination, new-message cursors, whole-message fetch
  headers.py       # header parsing and decoding
  content.py       # MIME walking, body selection, HTML-to-text
  extract.py       # attachment text extraction in an isolated process
  attachments.py   # safe save-to-disk
  service.py       # tool logic, validation, agent-safe errors
  server.py        # MCP tool registration and startup
```

**Stack:** the official MCP Python SDK over stdio; `imapclient`, called through a thread under a single lock because an IMAP connection is stateful; `pypdf`, `python-docx`, `openpyxl`, `html-text`, `charset-normalizer`. Dev: `pytest`, `pytest-asyncio`, `pytest-cov`, `ruff`, `pyright` (strict), and GreenMail in Docker for integration tests.

## 9. Development workflow

Production code is written test-first: write one failing test, watch it fail for the expected reason, write the minimum code to pass, then refactor with the suite, `ruff` and `pyright` green.

- **Tests describe behaviour, not implementation.**
- **Security properties come first.** Scope-escape and fail-closed tests are written before happy paths.
- **Bugs start with a failing test**, especially anything that could expose mail outside the folder.
- **I/O sits behind narrow boundaries.** `ReadOnlyMailbox` has an in-memory `FakeMailbox` that records commands, and a contract test runs the same checks against the fake and against GreenMail. Tools are driven through an in-process MCP client.
- **Fast feedback.** Unit tests run in seconds. Integration tests (`-m integration`) are excluded by default.

## 10. Decisions log

1. **Seen state:** never shown to the agent, and there's no `unseen_only` filter. Monitoring uses `check_new_messages` cursors instead.
2. **HTML bodies:** text only by default. Raw HTML is available only with `--allow-raw-html`. HTML-to-text (`html-text`, on lxml) drops scripts, styles and comments. Hidden elements are not removed: the converter targets ordinary email, and text hidden with CSS is shown.
3. **TLS flag:** a single `--security tls|starttls` flag.
4. **Summaries are headers-only:** no snippet or attachment flag, which would need a body or BODYSTRUCTURE fetch per message. `received_at` is the server's `INTERNALDATE`; `date` is the sender-claimed `Date` header (ISO 8601 or null).
5. **Search inputs:** the parameter is `sender` (not `from`, a Python keyword) and uses `HEADER From`, because GreenMail's `FROM` matches whole addresses only. Search text must be 1–200 printable characters; dates must be `YYYY-MM-DD`.
6. **Agent-facing errors are generic:** `message not found`, `attachment not found`, invalid page token or cursor, and `the mailbox is temporarily unavailable`. Server details go to stderr only.
7. **Unknown arguments:** the MCP SDK silently ignores them, so `format` without `--allow-raw-html`, or a `folder` argument, has no effect.
8. **Attachments come from the whole-message fetch**, avoiding parsing server-supplied BODYSTRUCTURE at the cost of downloading whole messages. Known gap: no memory limit on the extraction process (`RLIMIT_AS` isn't reliably enforced on macOS).
9. **GreenMail differences from RFC 3501**, encoded in the contract tests and `FakeMailbox`: `UID n:*` doesn't include the highest UID when it's below `n` (the index tolerates both); `RFC822.SIZE` counts the body only (the downloaded length is re-checked against the limit); `BODY[HEADER]` may omit the terminating blank line.
10. **Reconnects:** `IMAPClientAbortError` and `OSError` are `ConnectionLost`; bad credentials are `LoginFailed`. The first retry is immediate, then backoff of 1s, 2s, 4s… capped at 30s, 3 attempts in all. Command errors are never retried. A login failure is final: every later call fails fast with a message telling the agent not to retry, and no login is attempted until the process restarts, because each attempt with bad credentials counts towards account lockout. After reconnecting, the folder is re-examined; if UIDVALIDITY changed, the operation is aborted and no stale UID can be used until the folder is examined again.
11. **Timeouts:** the IMAP socket has a 60s timeout, so a hung server can't block every tool call (calls share one connection behind a lock).
12. **Integration tests** run over plain IMAP because GreenMail's certificate is self-signed. `\Recent` is excluded from flag comparisons: clients can't store it.
13. **Ordering:** listing is newest-first by UID, which tracks arrival order within one folder. Pagination resumes below the last UID returned, so it never skips or repeats a message.
14. **Repeated options are errors**, so `--folder A --folder B` can't silently pick one.
15. **Single-folder scope (2026-12-07):** the original design had four rule types (folder, delivered-to `+suffix`, DMARC-verified sender, subject keyword) with `any`/`all` combination, scan folders, an IMAP SEARCH prefilter verified by a policy engine, a decision cache, and startup header diagnostics. That was replaced by one required folder. Header-based rules needed MTA-specific setup (delivery headers, authserv-ids) and a lot of parsing code that had to be exactly right to stay safe. A folder filled by the user's own server-side filters achieves the same goals, and the scope can be enforced structurally instead of by evaluating every message.
16. **Search values are sent as literals (2026-12-07):** imapclient only quotes a value containing a space, `"` or `\`, so anything else went to the server as raw IMAP syntax. A search for `{5}` announced a literal and hung the connection until the 60s timeout, three times over with the service lock held; `(` gave `BAD`. Values from the agent are now typed `SearchText` and the adapter always sends them as synchronising literals, whatever they contain.
17. **Explicit connection states (2026-12-07):** `ReconnectingMailbox` holds one `_State` (disconnected, connected with or without the folder examined, login rejected, closed) instead of three loosely related fields. Only success and `CommandFailed` (NO/BAD) keep a connection; an unparseable response or any exception that interrupts a command discards it, so a connection out of step with the server is never reused. UID commands are refused, without sending anything, until the folder has been examined.
18. **Cursor resets redeliver rather than skip (2026-12-07):** after a UIDVALIDITY change, `check_new_messages` used to jump to the newest UID, silently dropping mail that arrived since the old cursor. It now redelivers the folder from the oldest message with `reset` set, preferring duplicates to lost mail.
