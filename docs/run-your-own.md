# Run your own

You need a machine with Docker, and a public https address that points to it (a reverse proxy with a certificate). The Nextcloud servers people connect must be reachable by public https too, at the root of their address (not under a path such as `/nextcloud`).

## 1. Settings

Copy `config.example.toml` to `connector.toml` and set your own values. Nothing in this file is secret.

| Setting | What it is |
|---|---|
| `public_url` | Your public https address, for example `https://nextcloud.example.org` (no path) |
| `source_url` | Where people find the source of the code you run. If you changed it, your own copy (AGPL, section 13) |
| `state_dir` | Where the connector keeps its database. Leave `/data` |
| `allowed_servers` | The only Nextcloud servers people may connect (exact). Empty: any public Nextcloud |
| `other_assistants` | `false`: only the assistants the connector knows. `true`: any other one, after the person's explicit Allow |
| `denied_hosts` | Hosts the connector must never call |

## 2. Start

```sh
docker compose up -d --build
```

It listens on `127.0.0.1:8120` only, keeps its data in a named volume, and runs read-only, without extra rights. Put your reverse proxy with https in front of it. The connector trusts `X-Forwarded-For` and `X-Forwarded-Proto` only from the proxy you name with `--forwarded-allow-ips`: name that one exactly.

Check that it answers: `curl https://nextcloud.example.org/healthz`

## 3. Connect

Add `https://nextcloud.example.org/mcp` in your assistant: [assistants.md](assistants.md). Then the page asks for the address of Nextcloud (a pasted page address is fine: only the host is kept) and opens Nextcloud's own Grant access page. Nextcloud then lists a new app password named "Assistant connector" under *Settings › Security*.

The other way: **Paste an app password instead**. In Nextcloud, *Your picture › Settings › Security › Create new app password* (an administrator's menu says *Personal settings*), then paste the user name and the app password.

Two Nextcloud servers in one assistant: add one address per server, with the server in it, for example `https://nextcloud.example.org/cloud.example.com/mcp`.

## Good to know

- The connector accepts Nextcloud 28 or newer, installed and not in maintenance.
- Searching by name on a very large Nextcloud can be slow. After one search that takes too long, the assistant is told to use the file's path for a few minutes.
- A write is confirmed by reading the bytes back.
- App passwords do not end by themselves. A connection nobody uses for 30 days can no longer be opened, and is deleted; its app password stays listed in Nextcloud until the person deletes it there.
- What it keeps: the app password, encrypted; the person's name and address, to show who is signed in; and, for a change made with an idempotency key (so a repeat does not write twice), the key, a hash of the arguments and the answer.
