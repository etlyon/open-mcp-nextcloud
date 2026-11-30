This code was written with the help of generative AI tools and reviewed by ETLYON. It is intended for professional use; test it in your environment before production. Provided as is, without warranty.

# open-mcp-nextcloud

Your AI assistant finds, reads and files your Nextcloud documents, as you, with your own rights. It reads PDF, Word, Excel, PowerPoint, OpenDocument and text files. It works with Claude, ChatGPT, Le Chat, eBot and other assistants that can add a connector by its address. Nextcloud 28 or newer.

**Good to know first**

- **It asks you first.** Writing a file, moving and deleting always wait for your yes. What is deleted goes to your Nextcloud trash.
- **You do not give your password.** You click **Grant access** in your own Nextcloud, which makes an app password for this connection only.
- **You can stop at any time.** The app password is deleted in Nextcloud when your assistant ends the connection, and you can delete it there yourself.

## What your assistant can do

| | Yes | Asks you first | Never |
|---|---|---|---|
| Files | search by name, list and read (up to 25 MB per file) | write, move, delete | open files you cannot open yourself |
| Folders | list, create | move, delete | share, or change who has access |

## Use ETLYON's hosted copy

**Today it accepts only the Nextcloud servers of organizations ETLYON has added.** If yours is not one of them, it refuses your address: run your own copy (below).

1. In your assistant, add a connector with this address: `https://hub.apps.etlyon.ai/mcp`. Where to click in each assistant: [docs/assistants.md](docs/assistants.md).
2. A page opens. Type the address you open Nextcloud with, for example `cloud.example.com`.
3. Click **Open Nextcloud**, then **Log in** and **Grant access** there. Come back: the page connects by itself. Not possible? Choose **Paste an app password instead**.

To stop: remove the connector in your assistant. Then look in Nextcloud (Settings › Security): if the app password is still listed, delete it there.

## Run your own

One Docker command behind your own https address: [docs/run-your-own.md](docs/run-your-own.md).

## Security

- The app password is stored encrypted; only your assistant's live sign-in can open it. A copy of the disk or of a backup opens nothing. No chat content is kept.
- Only public https Nextcloud servers can be connected, never a machine of a private network, and each person reaches only the server they connected.
- The code reviewed and the code published are the same version: **0.2.0**. What was checked: [SECURITY_REVIEW.md](SECURITY_REVIEW.md). How it protects you, and how to report a problem privately: [SECURITY.md](SECURITY.md).

## Licence

AGPL-3.0-or-later ([LICENSE](LICENSE)). Libraries: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). Not affiliated with Nextcloud GmbH.
