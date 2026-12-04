# Run your own

The short way is in the [README](../README.md). This page is the reference. The Nextcloud servers people connect must be reachable by public https too, at the root of their address (not under a path such as `/nextcloud`).

## 1. Settings

Copy `config.example.toml` to `connector.toml` and set your own values. Nothing in this file is secret.

| Setting | What it is |
|---|---|
| `public_url` | Your public https address, for example `https://nextcloud.example.org` (no path) |
| `source_url` | Where people find the source of the code you run. If you changed it, your own copy (AGPL, section 13) |
| `state_dir` | Where the connector keeps its database. Leave `/data` |
| `allowed_servers` | The only Nextcloud servers people may connect (exact). Empty: any public Nextcloud |
| `other_assistants` | `false`: only the assistants the connector knows. `true`: any other one, after the person's explicit Allow |
| `denied_hosts` | Hosts the connector must never call. A name here also stops every name under it. The connector's own address is refused only as that exact name, so a Nextcloud under that domain can still be connected |

To limit what one person's assistant may do, set `OPEN_CONNECTORS_ACCOUNTS_DIR` to a folder on this machine and put `policy.yaml` in `<that folder>/<host>/<user-id>/`. The host is the Nextcloud address without `https://`, in lower case. The user id is the one Nextcloud uses for that person, not the display name. The file holds lists named `deny`, `ask` and `allow`, each a list of tool names. A tool in `deny` is hidden and refused. The same file still applies after the person connects again. If the variable is unset, the usual rules stay. If it is set and that folder is not there, every tool is refused. A person with no file keeps the usual rules.

## 2. Start

`./update.sh` takes the latest stable release, starts it and checks it. The connector listens on `127.0.0.1:8120` only, keeps its data in a named volume, and runs read-only, without extra rights.

### https with the Caddy that comes with it

Write `.env` with `DOMAIN=nextcloud.example.org` and `COMPOSE_PROFILES=caddy`. It opens port 443, and gets and renews its certificate by itself.

### Your own Caddy

One site in `/etc/caddy/Caddyfile`, then `systemctl reload caddy`:

```
nextcloud.example.org {
    reverse_proxy 127.0.0.1:8120
}
```

### Your own Nginx

One site, then `nginx -t`, `systemctl reload nginx` and `certbot --nginx --redirect -d nextcloud.example.org`, which adds the certificate and renews it (certbot's check needs port 80 as well):

```nginx
server {
    listen 80;
    listen [::]:80;
    server_name nextcloud.example.org;
    client_max_body_size 40m;

    location / {
        proxy_pass http://127.0.0.1:8120;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 330s;
    }
}
```

Either way the proxy runs on the same machine. `compose.yaml` gives the connector a network of its own (`172.31.120.0/24`) and makes it trust forwarded addresses only from the proxy, so that it counts each visitor separately. If that network is taken, put another one in `.env`: `SUBNET=172.31.200`.

### From source

```sh
docker compose -f compose.yaml -f compose.build.yaml up -d --build
```

without an `IMAGE` line in `.env`. The weekly check does not apply then: you update by pulling the source and building again.

## 3. Connect

Add `https://nextcloud.example.org/mcp` in your assistant: [assistants.md](assistants.md). Then the page asks for the address of Nextcloud (a pasted page address is fine: only the host is kept) and opens Nextcloud's own Grant access page. Nextcloud then lists a new app password named "Assistant connector" under *Settings › Security*.

The other way: **Paste an app password instead**. In Nextcloud, *Your picture › Settings › Security › Create new app password* (an administrator's menu says *Personal settings*), then paste the user name and the app password.

Two Nextcloud servers in one assistant: add one address per server, with the server in it, for example `https://nextcloud.example.org/cloud.example.com/mcp`.

## 4. Updates

`./update.sh` by hand, or every week with `./update.sh --weekly` (a systemd timer, `open-mcp-nextcloud-update.timer`; `--no-weekly` takes it away). Each time:

1. It asks for the latest stable release of the place you cloned from. Pre-releases and older versions are never taken.
2. It checks the release's signature with the key in `release-key`, and takes exactly the files and the image the signature names. Without a right signature nothing is changed.
3. It stops the connector, copies its data aside, starts the new version and checks it: `/healthz` answers, and `/mcp` without a sign-in is refused.
4. If the check fails, the files, the image and the data of the version before come back, and that release is not tried again.

An update that was cut off half way is put right by the next run. Files of this folder that you changed by hand stop an update before it begins: your own settings belong in `.env`, `connector.toml` and `compose.override.yaml`.

What happened is in `update.log`. If there is a program `./notify`, it is called with a failure as its argument: put there what tells you (a mail, a chat message).

An update runs the code its publisher signed: if you want to read it first, leave the weekly check off. What the signature protects and what it does not: [SECURITY.md](../SECURITY.md).

To check a release yourself, download its `release.txt` and `release.txt.sig` and run:

```sh
ssh-keygen -Y verify -f release-key -I release -n open-mcp-release -s release.txt.sig < release.txt
```

## Good to know

- The connector accepts Nextcloud 28 or newer, installed and not in maintenance.
- Searching by name on a very large Nextcloud can be slow. After one search that takes too long, the assistant is told to use the file's path for a few minutes.
- A write is confirmed by reading the bytes back.
- App passwords do not end by themselves. A connection nobody uses for 30 days can no longer be opened, and is deleted; its app password stays listed in Nextcloud until the person deletes it there.
- What it keeps: the app password, encrypted; the person's name and address, to show who is signed in; and, for a change made with an idempotency key (so a repeat does not write twice), the key, a hash of the arguments and the answer. That record goes when the connection goes, and after seven days. One connection keeps at most 200 records, and a stored answer is at most 8 KB. A larger answer is returned once and is not kept. A key used after its record has gone writes again.
