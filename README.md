# safe-imap-mcp-server

A stdio [MCP](https://modelcontextprotocol.io) server that gives an AI agent **read-only** access to **one folder** of an IMAP mailbox. The rest of the mailbox is invisible: other folders can't be listed, searched, fetched or even named.

Choose the folder with `--folder`. To control what the agent sees, file mail into that folder with your mail server's filters (Sieve, server-side rules) or by hand.

The server never changes the mailbox. The folder is opened read-only (`EXAMINE`) and messages are fetched with `BODY.PEEK`, so nothing is ever marked as read.

## How the folder scope is enforced

- **The IMAP connection is bound to the folder.** The adapter is created with the configured folder name and has no way to open any other folder or list folders. No tool takes a folder argument.
- **IDs can't point elsewhere.** Message IDs, page tokens and cursors contain only a UIDVALIDITY and a UID, never a folder name, so a forged ID can only name a message in the configured folder. Nonexistent, stale and made-up IDs all return the same `message not found`.
- **The folder is only as trustworthy as what files mail into it.** Anyone who can get mail filed into the folder can show it to the agent. If a filter matches on headers a sender controls (subject, From), a sender can match it on purpose.

### Other protections

- **Content is labelled untrusted.** Email bodies and attachments are returned with a notice that they're untrusted content, and the tool descriptions tell the agent not to follow instructions found in them.
- **Text only by default.** HTML bodies are converted to plain text, without scripts, styles or comments. Raw HTML is only available with `--allow-raw-html`.
- **Attachments are handled defensively.** Size limits apply before parsing, DOCX/XLSX files are checked for zip bombs, and text extraction runs in a separate process that's killed after 30 seconds. Saved files get generated names, so an attacker's filename can't choose the path.
- **Dropped connections recover.** The server reconnects with backoff. After a failed login it doesn't try again until restarted, so a changed password can't lock the account.

## Install

Requires [uv](https://docs.astral.sh/uv/) and Python 3.13+.

Run it straight from GitHub with `uvx`; there's nothing to install separately:

```sh
uvx git+https://github.com/tomtaylor/safe-imap-mcp-server --help
```

## Configure your MCP client

The password comes from `SAFE_IMAP_PASSWORD` or a password file, never a CLI flag, so it doesn't show up in `ps`. With most providers you'll need an app password.

Claude Code:

```sh
claude mcp add safe-imap \
  -e SAFE_IMAP_PASSWORD_FILE=$HOME/.config/safe-imap/password \
  -- uvx git+https://github.com/tomtaylor/safe-imap-mcp-server \
     --host imap.example.com --username me@example.com --folder Agent
```

Other clients (JSON config):

```json
{
  "mcpServers": {
    "safe-imap": {
      "command": "uvx",
      "args": ["git+https://github.com/tomtaylor/safe-imap-mcp-server"],
      "env": {
        "SAFE_IMAP_HOST": "imap.example.com",
        "SAFE_IMAP_USERNAME": "me@example.com",
        "SAFE_IMAP_PASSWORD_FILE": "/home/me/.config/safe-imap/password",
        "SAFE_IMAP_FOLDER": "Agent"
      }
    }
  }
}
```

The server refuses to start if the folder doesn't exist. Folder names are case-sensitive, except `INBOX`, and nested folders use your server's separator, e.g. `Agent/Invoices` or `Agent.Invoices`.

## Configuration

Each option can be a CLI flag or an environment variable; the CLI wins. Giving an option twice is an error.

| CLI | Env | Notes |
|---|---|---|
| `--host` | `SAFE_IMAP_HOST` | Required |
| `--port` | `SAFE_IMAP_PORT` | Default 993 |
| `--security` | `SAFE_IMAP_SECURITY` | `tls` (default) or `starttls`. Certificates are always verified; plaintext isn't supported. |
| `--username` | `SAFE_IMAP_USERNAME` | Required |
| `--password-file` | `SAFE_IMAP_PASSWORD_FILE` | Or set `SAFE_IMAP_PASSWORD`. Exactly one is required. |
| `--folder` | `SAFE_IMAP_FOLDER` | Required. The only folder the agent can see. |
| `--allow-raw-html` | `SAFE_IMAP_ALLOW_RAW_HTML` | Adds a `format` option to `get_message` for raw HTML bodies |
| `--attachment-dir` | `SAFE_IMAP_ATTACHMENT_DIR` | Enables `save_attachment`, which saves files here |
| `--attachment-agent-dir` | `SAFE_IMAP_ATTACHMENT_AGENT_DIR` | The same directory as the agent sees it (see below). Defaults to `--attachment-dir`. |
| `--max-attachment-bytes` | `SAFE_IMAP_MAX_ATTACHMENT_BYTES` | Default 25 MB |
| `--max-message-bytes` | `SAFE_IMAP_MAX_MESSAGE_BYTES` | Default 50 MB. Bodies of bigger messages aren't downloaded. |
| `--max-body-chars` | `SAFE_IMAP_MAX_BODY_CHARS` | Default 50,000. Also the cap on extracted attachment text. |
| `--log-level` | `SAFE_IMAP_LOG_LEVEL` | Default `INFO`. Logs go to stderr; stdout carries MCP traffic. |

### Attachment directories

`save_attachment` only exists when `--attachment-dir` is set. The directory the server writes to and the path the agent should use for it can differ, for example when the agent runs in a container:

```sh
safe-imap-mcp-server ... \
  --attachment-dir /home/me/agent-workspace/attachments \
  --attachment-agent-dir /workspace/attachments
```

Files are written to `/home/me/agent-workspace/attachments/…` and the tool returns `/workspace/attachments/…`. Saved files have mode `0600` and names like `3f2a9c1e0b7d-2-invoice.pdf`. Existing files are never overwritten, and saving the same attachment twice reuses the file.

## Tools

| Tool | What it does |
|---|---|
| `list_messages` | Messages in the folder, newest first, with `since`, `limit` and paging |
| `search_messages` | Searches the folder by `text`, `sender`, `subject`, `since` and `before` |
| `check_new_messages` | Returns messages newer than a cursor, plus a new cursor. Call it without a cursor to get a starting point. This is the main way to monitor the folder. |
| `get_message` | Headers, the body as text, and the attachment list |
| `get_attachment_text` | Text from PDF, DOCX, XLSX, HTML, plain text, CSV, Markdown and JSON attachments |
| `save_attachment` | Saves an attachment's original file and returns its path. Only with `--attachment-dir`. |

Read/unread state is deliberately not shown to the agent.

## Limitations

- One folder per server. To give an agent several folders, run one server per folder.
- Messages are downloaded whole (up to `--max-message-bytes`) to read attachments.
- Text extraction has a timeout and size limits but no memory limit.
- Tested against GreenMail and with unit tests. Behaviour varies between IMAP servers.

## Development

The project is built test-first; see [`docs/PLAN.md`](docs/PLAN.md) for the design, threat model and decision log.

```sh
git clone https://github.com/tomtaylor/safe-imap-mcp-server.git
cd safe-imap-mcp-server
uv sync
uv run pytest                 # unit tests (fast; no network)
uv run pytest --cov           # with branch coverage
uv run ruff check . && uv run ruff format --check .
uv run pyright
```

Integration tests run against [GreenMail](https://greenmail-mail-test.github.io/greenmail/) in Docker:

```sh
docker run --rm -d --name greenmail -p 3143:3143 greenmail/standalone:2.1.2
SAFE_IMAP_TEST_HOST=localhost uv run pytest -m integration
docker stop greenmail
```

They check that the adapter behaves the same against a real server as against the in-memory fake, and run every tool end to end, including attempts to reach mail in other folders. They also check that no message flags change.
