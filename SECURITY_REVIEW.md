# Security review

Version **0.2.7** tells an address that does not exist apart from a failed lookup. A name service that is silent, slow, busy or broken no longer makes the page blame the address: it asks the person to try again. Only the name service's own word, no such name or no address for it, says the address is wrong. A system error during the lookup shows that same page instead of a server error. Tests ask through the real first page with a made-up name service.

Version 0.2.6 keeps Not now usable by allowing the selected, validated callback origin alongside the connector on each active sign-in page. The registered callback address is checked before the page is served. A malformed flow without a callback stays same-origin. A repeated cancellation still returns the first decline.

Version 0.2.5 returns the existing decline for a repeat Not now in the same authenticated browser and form for 60 seconds. The sign-in still ends and its temporary app password is removed once. Tests cover a missing browser binding, invalid form token and overlapping submissions.

Version 0.2.4 lets the operator open the account or server list for an exact assistant callback. Tests exercise the configured callback, a different callback on the same host, and access after removing the opt-in.

Version `v0.2.3` changes file writes so they can create files without replacing them. The file write tests check that creating a file succeeds, and that replacing a file still requires confirmation.

The findings and automated results below cover the earlier `v0.2.2` release.

## Result

One independent source review checked the sign-in fix in 0.2.0. Its complete findings list is kept separately; findings outside this release are planned for 0.2.x. The earlier independent reviews were on the code before it.

Automated checks on this version:

- Tests: **100 run; 87 passed; 13 skipped**. The skipped tests need a real account.
- `pip-audit` on the exact, hash-locked libraries: **no known vulnerabilities**.
- Semgrep, the free Python and secrets rules: **0 findings**.
- gitleaks on the complete history: **0 leaks**.
- Every library, and the tool that packs the code, is locked by hash; the container installs them with `--require-hashes --no-deps`, its base images are taken by digest, and it runs as uid 10001.

## What was looked at

- The sign-in (OAuth 2.1), the assistants' identities and redirect addresses; Nextcloud app passwords are never passed on to an assistant.
- A person can connect only a public https Nextcloud server that passes the address checks and the operator's list, if there is one.
- Read and write rights, the per-account policy, sizes, timeouts and rate limits are enforced by the connector, not by instructions to the assistant.
- App passwords are encrypted at rest with a key that only the live sign-in opens. Logs and error pages contain no password.
- PDF, office and OpenDocument text is extracted in a child process with limits on input, expansion, output, CPU, memory and time.
- Writing, moving and deleting keep their confirmation and their protection against running twice; a write is confirmed by reading the bytes back.

## What remains with whoever runs it

End https at a maintained reverse proxy; expose only the public https address; keep the container and the host up to date; protect and back up the data volume; set `allowed_servers` when the service is for a fixed set of Nextcloud servers; read the changes before you update. No particular proxy, firewall, host or assistant subscription was reviewed.

Report a suspected problem privately, as [SECURITY.md](SECURITY.md) says.
