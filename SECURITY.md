# Security

## Reporting a problem

Please report security problems **privately** to **contact@etlyon.com**, not in a public issue. We answer within a few working days and credit reporters who wish it.

## How it protects you

- **Only the person's own server, only over https.** The address a person types is checked before anything is sent: https on port 443, a public host name (no IP address, no user name or password in it, no query; of a pasted page address only the host is kept). Every address behind that name must be public: no private, loopback, link-local, carrier-grade NAT, multicast or metadata range, in IPv4 or IPv6. The connection goes to the checked address with the real host name for TLS, so DNS cannot change in between. No redirects are followed and no proxy settings are read from the environment. The operator can list the only servers allowed, and hosts that must never be called.
- **No master key.** Each connection's app password is encrypted with its own random key, stored only wrapped by that connection's live sign-in (kept only as hashes) or, while you sign in, by a key in your browser's cookie. A copy of the database, the disk or a backup opens nothing. Thirty days without use, and the app password can no longer be opened; it is then deleted.
- **Sign-in.** OAuth 2.1 with PKCE (S256), exact redirect addresses, each sign-in bound to one connector address, `iss` on every authorization response, one-time codes, rotating refresh tokens with reuse detection, revocation = disconnect. An assistant the connector does not know shows its return address and must be explicitly allowed; the operator can refuse such assistants entirely.
- **Pages.** No script; strict Content-Security-Policy; no framing; a CSRF token, a browser-bound cookie and a same-site check on every form.
- **Grant access in your own Nextcloud.** The approval page, the waiting and every tool call go to the host the person typed, nowhere else. Of Nextcloud's answer the connector keeps only two tokens (strict pattern) and rebuilds both addresses from the checked server; an address on another host is refused. The waiting token, which receives the app password, is kept only encrypted under the person's browser cookie, never in the page or the logs.
- **The app password ends with the connection.** It is deleted in Nextcloud when the connection is revoked, when the assistant's sign-in is refused, and at once when a sign-in is cancelled or its server changed after access was granted, always on the server that granted it. A pasted app password is the person's own and is never deleted on cancel.
- **Fair waiting.** Sign-ins waiting on one server share its requests fairly, so nobody can block another person's sign-in.
- **Your yes.** Writing a file, moving and deleting run only after your own answer in the assistant's confirmation form. An assistant that cannot ask you cannot run them.
- **Files travel only as text or bytes.** No tool reads a file from the connector's machine (a test scans the source to keep it so). Documents are read in a short-lived process with limits on size, memory and time, and XML only without a document type, so no entity is ever expanded.
- **One person, one connection.** Write keys, confirmations and the one-search-at-a-time rule belong to one connection and are never shared between people.

## What to know before you run it

- **Updates run code, and only signed code.** Each release carries `release.txt` (this connector, the release, the commit of its files, the digest of its image) and a signature of it. `./update.sh` checks that signature with `release-key` or the temporary `release-key.next` during a key change, follows stable releases in order, and takes exactly the signed commit and image. No signature, a wrong one, or files that are not the signed ones: nothing is changed, what runs goes on, and the reason is in `update.log`. The signing key is not on GitHub, so whoever takes over the GitHub account can neither update your server nor put an older release back. Before a release is signed, its image is built a second time elsewhere and compared file by file.
- **What the signature does not protect.** A stolen signing key. A fault in code we signed ourselves: the review is what checks the code. Your first install: it trusts the key in the files you cloned, so a GitHub account already taken over at that moment could give you another key. Somebody who can only keep new releases from reaching you. If you want to read a release first, leave the weekly check off.
- Files are untrusted data, not instructions. A model that read hostile text can still ask for an ordinary change that can be undone; scopes and the per-account policy narrow what it may change. The operator writes that policy for one Nextcloud host and one Nextcloud user (`docs/run-your-own.md`).
- Rate limits are counted in one process. A second worker does not share them.
- A hostile document can cost its full time and memory limit once per call.
- An app password whose connection ended unused (30 days) can no longer be opened, so the connector cannot delete it: it stays listed in Nextcloud (Settings › Security), where the person can delete it. The same holds for a sign-in the person left without *Not now*.
- Nextcloud's approval page is a plain link. Someone could start a sign-in on a connector they control and send a person that link; a person who then clicks Grant access gives that app password away. Nextcloud names the app asking ("Assistant connector"). Grant access only from a page you opened yourself; the connect window never asks anyone to send the link on.
- A connector reachable from the internet is a way to reach the servers people type. Keep the outgoing firewall of its machine tight, and list your own inside services with public names in `denied_hosts`.
- Someone who adds a look-alike connector address and grants access there gives that access away. The window always shows the server and the assistant asking.
