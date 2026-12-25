# sorbonne-mcp

An [MCP](https://modelcontextprotocol.io) server that lets Claude, or another assistant, read and
act on a Sorbonne Université **Moodle** and **Zimbra** account: courses, deadlines, files, hand-ins, grades, forums and messages on one side; mail and
calendar on the other. It runs on your own machine (stdio) or on a server of yours (HTTP).

It uses the official Moodle web service and Zimbra's own SOAP interface, with your own login.

> This is a personal project, not affiliated with or endorsed by the university. It stores your
> password and can send mail and hand in work in your name: read [Safety](#safety) first, and make
> sure your use of it is allowed by your university's IT rules.

## Tools

| | Read | Write | Marked destructive |
|---|---|---|---|
| **Moodle** | `courses` `course` `deadlines` `assignment` `grades` `forums` `discussions` `discussion` `conversations` `messages` `find_user` `calendar` `download` | `start_discussion` `reply` `send_message` `create_event` `set_completed` | `save_submission` `submit_for_grading` `edit_post` `delete_post` `delete_event` `call` |
| **Zimbra** | `folders` `search` `get` `download_attachment` `calendar` | `send` `reply` `forward` `save_draft` `send_draft` `organize` `create_event` `answer_invitation` | `delete` `edit_event` `cancel_event` |

Names are prefixed: `moodle_courses`, `zimbra_send`. `moodle_call` runs any other Moodle
web-service function the account is allowed to use. In HTTP mode there is one more tool,
`file_upload_link`.

## Run it on your own machine

Needs [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/ObvMamut/sorbonne-mcp && cd sorbonne-mcp
uv sync
uv run sorbonne-mcp setup    # asks for the addresses, login and password, and tries them
uv run sorbonne-mcp probe    # optional: what this account allows (reads only)
claude mcp add --scope user sorbonne -- uv run --directory "$PWD" sorbonne-mcp serve
```

`setup` wants the addresses you see in the browser when you open your Moodle and your webmail, the
login of the university's sign-in page, and your e-mail address. It types the password into
nothing but that sign-in page and Zimbra.

Attachments and hand-ins are given as absolute paths; downloads go to `~/Downloads/sorbonne`.

## Run it on a NAS

Written for a Synology with Container Manager and Tailscale, reachable as `ssh nas`. The port is
only opened on the NAS itself; Tailscale passes your own devices on to it.

1. Create `/volume1/docker/sorbonne-mcp/config/deploy.env` on the NAS:

   ```sh
   APP_UID=1026                          # `id -u` on the NAS
   APP_GID=100
   MEM_LIMIT=512m
   SORBONNE_MCP_URL=http://<tailscale address of the NAS>:8790
   ```

2. Run `scripts/deploy.sh`. The first time it only builds the image.
3. Store the account, in a terminal of your own:

   ```sh
   ssh -t nas 'cd /volume1/docker/sorbonne-mcp && /usr/local/bin/docker run --rm -it \
     -v "$PWD/data:/data" sorbonne-mcp:local sorbonne-mcp setup'
   ```

4. Run `scripts/deploy.sh` again; it starts the server.
5. Add it to Claude Code on a device in your tailnet:

   ```sh
   claude mcp add --transport http --scope user sorbonne http://<tailscale address>:8790/mcp \
     --header "Authorization: Bearer $(ssh nas cat /volume1/docker/sorbonne-mcp/data/access_token)"
   ```

Files travel through links that work once and expire after ten minutes.

### Using it from a cloud assistant

An assistant that runs in somebody's cloud (the Muse app, for example) cannot reach your tailnet.
For those there is a second, **public** server with the same tools, reading and writing, and a
token of its own; the main server's token does not open it. Only this one should ever get a public
address.

> Whoever holds its token can read and send mail, hand in work and delete things in your name, from
> anywhere. Use an assistant that asks you before it changes anything.

1. Add to `deploy.env`, then run `scripts/deploy.sh`:

   ```sh
   COMPOSE_PROFILES=public
   PUBLIC_URL=https://<nas>.<tailnet>.ts.net
   ```

2. Allow HTTPS certificates and Funnel in the Tailscale admin console, then on the NAS:

   ```sh
   tailscale funnel --bg 8791         # tailscale funnel --https=443 off   closes it again
   ```

3. Give the assistant `https://<nas>.<tailnet>.ts.net/mcp` and, as a bearer token, the content of
   `data/public_token`. To replace a leaked token, delete that file and run
   `docker restart sorbonne-mcp-public`.

This server used to be read-only. A `data/read_only_token` from that time opens nothing any more:
give the assistant the new token, and delete that file and `data/links-read-only`.

Whatever such an assistant reads, its operator can read too. Assistants that insist on OAuth, such
as claude.ai on the web, cannot use this server.

## Safety

- **Writes happen at once.** The server asks for no confirmation of its own; it marks its tools as
  reading, writing or destructive, and your client's permissions decide. Do not allow
  `moodle_submit_for_grading`, `moodle_call` or `zimbra_send` without being asked, unless you mean it.
- **No write is ever sent twice.** If an answer does not arrive, the tool says that the change may
  or may not have been made.
- **Mail and Moodle pages are written by other people.** Their text is handed over between
  markers as untrusted. That lowers the risk of instructions hidden in a message; it does not
  remove it.
- **Secrets** (password, Moodle token, access token) are files with mode 600 in
  `~/.config/sorbonne-mcp`, or in `data/` on the NAS. They are not encrypted, never logged and never
  shown to the client.
- **A rejected password stops all logins** until you run `setup` again, so the server cannot lock
  the account by retrying.

## Limits

- Quizzes can be seen but not taken.
- Editing a repeating calendar event changes the whole series; one occurrence can be cancelled.
- Files: up to 100 MB from Moodle and for uploads, 50 MB from Zimbra; the sites may allow less.

## Development

```sh
uv run pytest && uv run mypy && uv run ruff check && uv run ruff format --check
```

## License

[MIT](LICENSE)
