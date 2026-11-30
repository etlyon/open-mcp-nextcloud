# Add the connector to your assistant

Use the connector's full address, with `/mcp` at the end: the hosted copy's, named in the [README](../README.md), or your own, for example `https://nextcloud.example.org/mcp`. No key or header goes in the assistant: the connector opens its own sign-in page.

The menus below follow each maker's public instructions of 18 November 2026. They can move.

## Claude

Open **Customize > Connectors**, choose **+ Add > Add custom connector**, enter a name and the address, and continue. Keep the detected sign-in and choose **Use Claude's published identity (Recommended)**. Choose **Add**, then **Connect** if Claude asks.

Team and Enterprise: an owner first adds it in **Organization settings > Connectors > Add > Custom > Web**. Then each person uses **Customize > Connectors > Connect**.

Official instructions: <https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp>

## ChatGPT

Business, Enterprise and Edu, on the web. An admin, owner or authorized developer opens **Plugins**, chooses **+ > Add custom MCP server**, enters a name and the address, sets up the detected sign-in, accepts the notice and chooses **Create as a plugin**. In a new conversation, type `@` and pick it.

Official instructions: <https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt>

## Le Chat

An administrator opens **Connectors**, chooses **+ Add Connector > Custom MCP Connector**, enters a name without spaces and the address as **Server URL**, and chooses **Connect**. On Free, Pro and Student plans the account owner is the administrator.

Official instructions: <https://docs.mistral.ai/vibe/work/web/connectors/mcp-connectors>

## The sign-in page

The page that opens next belongs to the connector. Check its address, connect your own Nextcloud account, and allow only an assistant you added yourself. After you remove the connector from an assistant, look in Nextcloud (Settings › Security): if the app password is still listed, delete it there.
