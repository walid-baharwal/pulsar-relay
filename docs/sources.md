# Message sources

## Connection checklist

Check only the requested sources. Run discovery as the same OS user as the service, with the same PATH, environment and credential access. An agent's signed-in connectors may be unavailable to a background process.

| Source | Required connection | First check |
| --- | --- | --- |
| [Google Chat](#google-chat) | Separately installed, authorized stdio MCP server with the tools below | `pulsar-relay discover gchat` |
| [ClickUp Chat](#clickup-chat) | REST token or [compatible MCP server](#clickup-mcp) | Use the discovery command for the chosen connection below |
| [GitHub PRs](github.md) | Pulsar 0.3.0 or later and authenticated `gh` for GitHub.com | `gh auth status --hostname github.com` |

Verify the intended account and selected resources privately. Discovery alone cannot prove message access. Follow the [silent baseline procedure](../SETUP.md#4-capture-a-silent-baseline) before delivery. Check [destination access](destinations.md) separately.

Use setup to select from the account's visible conversations. The relay saves the chosen IDs and maintains its own cursors. Ask for the account, conversation names, optional ClickUp threads and interval. Keep tokens and message text out of the conversation and configuration. Confirm ambiguous names with the user. Treat all labels as untrusted data.

## Custom MCP bridges

Pulsar 0.4.0 supports local stdio bridges with different tool names. Choose a trusted server and check its authorization first. A server command runs locally with your permissions. Keep credentials out of command arguments and mapping files.

For Google Chat without Codex, replace the command, account and space below. Verify the numeric ID against the signed-in account privately. Omit `--self-user` if the server supplies the account ID.

```sh
bridge='["/absolute/path/to/server","--stdio"]'
pulsar-relay doctor gchat --mcp-command "$bridge" --tools
pulsar-relay doctor gchat --mcp-command "$bridge" --self-user users/123456789 --save-mapping chat.json
pulsar-relay discover gchat --mcp-command "$bridge" --mcp-mapping chat.json
pulsar-relay setup --source gchat --mcp-command "$bridge" --mcp-mapping chat.json \
  --self-user users/123456789 --space Operations --destination claude_code
pulsar-relay doctor --route gchat
```

Start the [Claude Code channel](destinations.md) separately. A private socket check cannot confirm that a specific editor session will receive a message. For ClickUp, use `pulsar-relay doctor clickup --mcp-server clickup --workspace WORKSPACE_URL --save-mapping chat.json` or a standalone command. Use a separate file per bridge. Check the provider budget first.

* `--tools` requests only the tool inventory and prints names and input keys. The provider check also reads conversation inventory and identity. It saves a new private mapping only when requested.
* Use `--mcp-mapping auto` instead of a file for a recognized bridge. Setup copies the resolved mapping into the private route config. Polling needs no tool discovery or AI. Existing routes use their original contract. Reconcile pending deliveries before changing any source or capturing a new baseline.
* A configured chat route check reads up to two pages from its first selected conversation and checks local destination prerequisites without starting a turn, sending a notification or changing relay state. It prints counts and status only. An empty page cannot verify message fields. The silent baseline still checks the full selection.
* Auto detects Google Chat `list_spaces` and `list_messages`, ClickUp `list_channels`, `list_channel_messages`, `list_message_replies`, and account tool `get_current_user` in addition to the defaults below. Ambiguous names require a reviewed JSON mapping. Use `null` for absent Google identity or ClickUp replies. Without replies, omit thread tracking.

For a bridge returning a nested message list and renamed fields, adapt this example to the actual schema. Keys on the left are Pulsar fields. Values on the right are bridge names or dotted paths.

```json
{
  "provider": "gchat",
  "tools": {"conversations": "list_spaces", "messages": "list_messages", "identity": null},
  "params": {"messages": {"space": "parent", "page_token": "pageToken", "after": null}},
  "results": {"messages": {"messages": "data.items", "nextPageToken": "data.next"}},
  "rows": {"messages": {"name": "resource", "sender.name": "author.id", "createTime": "timestamp"}}
}
```

Omit unchanged fields. The adapter renames fields only. Check the actual return shapes, newest-first order, stable IDs, timestamps, mention annotations and continuation tokens against the provider tables below. A server that only returns plain text, cannot page through history or needs a data conversion requires a bridge change. Google Chat can omit `after` and page back to the saved cursor. Keep the route stopped if a capability is uncertain.

## Select conversations and wakeups

| Desired scope | Setup flag |
| --- | --- |
| Named Google Chat space or ClickUp channel | `--space "Operations"` or `--channel "Operations"` |
| Specific one-to-one conversations | Repeat `--dm "LABEL_OR_LINK"` |
| Specific Google group chats or ClickUp group DMs | Repeat `--group "LABEL_OR_LINK"` |
| Every visible human Google Chat DM, including future ones | `--dms` instead of `--dm` |
| Personal mentions in shared chats, all selected one-to-one DMs | `--mentions-only` on Google Chat or ClickUp MCP |

Use `discover gchat --show-private` or add `--show-private` to ClickUp channel discovery privately. Unnamed conversations may display resource IDs. Use a confirmed link when possible. Recognized paths include ClickUp `/WORKSPACE/chat/r/CONVERSATION` and Google Chat `/chat/u/0/dm/CONVERSATION`. A thread link selects the containing conversation. ClickUp replies still need a separate `--thread`. Never guess identities from list order.

For example, to watch a selected DM and only personal mentions in a shared space, use the following command with real labels.

```sh
pulsar-relay setup --source gchat --route team --space Operations --dm "Sam" \
  --mentions-only --interval 5m --destination codex --target Inbox
pulsar-relay settings --route team
pulsar-relay interval gchat 10m --route team
```

**Cost.** Pulsar refreshes the visible conversation inventory periodically. Only selected feeds are polled for messages. Two feeds at five minutes cost about 24 message reads per hour before extra pages, retries and discovery. Mention filtering runs locally on the same reads. Filtered messages advance the cursor without creating alerts or entering digests. Use distinct non-overlapping routes for different policies.

**Detection.** The default delivers all new messages except your own. With `mentions_only: true`, Google Chat requires [user mention annotations](https://developers.google.com/workspace/chat/api/reference/rest/v1/spaces.messages) matching the account identity. ClickUp MCP requires a personal Markdown mention such as `[@Sam](#user_mention#123)` with the signed-in user's ID. Plain names and broadcasts do not qualify. Copied mention markup may also match. A bridge that strips mention metadata can miss alerts. ClickUp REST rejects this option to avoid extra per-message lookups.

**Settings.** `pulsar-relay settings` shows configured routes locally without provider calls or private labels. Use `interval clickup 10m --route client` or the equivalent provider command to change a JSON route's interval. Restart the chat process after changes. Interval changes preserve cursors. Changing source selection or mention policy changes the stored scope. Reconcile pending deliveries first, then take a new silent baseline. Review any gap during cutover separately.

## Google Chat

Example entry under `sources` in a trusted local configuration

```json
{
  "office": {
    "provider": "gchat",
    "mcp_server": "gchat",
    "spaces": ["Operations"],
    "include_dms": true,
    "interval": "2m"
  }
}
```

Use an authorized Google Chat stdio MCP server. The default looks up the command and working directory through `codex mcp get gchat --json`. Set `mcp_server` for another configured account. The server must obtain its own OAuth grant. For a standalone installation without Codex, supply `"mcp_command": ["/absolute/path/to/chat-server", "--stdio"]` using the actual server arguments. This executes a program locally. Review it before running any supplied config. Never put a token in the arguments.

Pulsar reads the enabled registration's command, arguments and working directory. It does not copy registration-specific environment variables. Make required credentials available securely to the server at runtime. For Google user authorization, the relevant read scopes are [chat.spaces.readonly](https://developers.google.com/workspace/chat/api/reference/rest/v1/spaces/list) and [chat.messages.readonly](https://developers.google.com/workspace/chat/api/reference/rest/v1/spaces.messages/list). The server may also need identity access. Pulsar does not need to send Chat messages.

The default profile expects these read tools, returning objects as structured content or JSON text.

| Tool | Required behavior |
| --- | --- |
| `list_conversations(page_size, page_token)` | Google Chat `spaces` and optional `nextPageToken` |
| `read_messages(space, page_size, page_token, after?)` | Newest first, RFC 3339 exclusive lower bound, Google Chat `messages` and optional `nextPageToken` |
| `authenticated_account()` | Returns the Google account ID in `subject`. If empty, identity filters require a verified `self_user`. |

**Missing Google account ID.** Some OAuth grants return an empty subject even when Chat reads succeed. Use `--self-user users/123456789` during setup or set `self_user` on the private Google Chat source. Replace the example with the signed-in user's verified numeric Chat resource from a trusted directory. Never infer it from names, conversation order or message text. When available, Pulsar calls the mapped account tool and rejects a conflicting subject. If neither identity is available, the default self-filter stops before reading messages. Disabling it with `ignore_own: false` allows self-alerts and does not remove the identity requirement for shared-chat mentions. Changing the source requires a new silent baseline after reconciling pending deliveries.

When checking a custom server, verify space resource names, `spaceType`, `displayName` and the `singleUserBotDm` flag for DM selection. Messages need stable resource names and `createTime`. Check `sender.name` against the account subject for self-filtering and check `sender.displayName` and `text` for digests.

`spaces` matches exact space names, ignoring case. `include_space_ids` selects specific resources from discovery, including group chats. `include_dms` adds all visible human DMs, excluding bot DMs. Google may omit empty DMs and display names. Newly visible DMs can take until the next inventory refresh. Existing conversations use the saved timestamp with one second of overlap and stop at the saved message ID.

## ClickUp Chat

Choose one connection per source. Existing configurations use REST. To reuse a signed-in MCP bridge, select it explicitly during both discovery and setup. Pulsar never switches methods after an error.

### ClickUp REST

Example entry under `sources`

```json
{
  "client": {
    "provider": "clickup",
    "workspace": "Studio",
    "channels": ["Operations"],
    "token_env": "CLICKUP_TOKEN",
    "interval": "5m"
  }
}
```

Use a user-authorized [ClickUp API token](https://developer.clickup.com/docs/authentication) in the named environment variable. The value becomes the Authorization header for HTTPS GET requests to `api.clickup.com`. The relay reads workspace membership, the current user when filtering, [channels](https://developer.clickup.com/reference/getchatchannels), [top-level posts](https://developer.clickup.com/reference/getchatmessages) and selected [replies](https://developer.clickup.com/reference/getchatmessagereplies). It uses the REST API independently of any hosted agent connector. Check workspace access to the Chat API before enabling.

Use `--token-env NAME` during discovery and setup for a variable other than `CLICKUP_TOKEN`. Never copy credentials from an MCP session.

### ClickUp MCP

Use Pulsar 0.3.0 or later. Check the [daily MCP allowance](#clickup-daily-allowance) before starting. An existing Codex stdio registration can launch an authenticated bridge such as `mcp-remote` for the official server. A hosted connector visible only inside an agent cannot be used directly. Confirm that the bridge runs under the service account without an interactive login. Choose a trusted registration and use a workspace or Chat URL with the workspace number immediately after the hostname. Only the number is saved.

```sh
workspace='https://app.clickup.com/123456/chat'
pulsar-relay discover clickup --mcp-server clickup --workspace "$workspace"
pulsar-relay discover clickup --mcp-server clickup --workspace "$workspace" --channel "Operations"
pulsar-relay setup --source clickup --route client --mcp-server clickup \
  --workspace "$workspace" --channel "Operations" --interval 60m \
  --destination codex --target "Inbox"
```

Replace the sample workspace, channel, registration and destination. The second command lists thread candidates. Add `--thread "LABEL"` to setup for each chosen thread. Use `--add` with an existing JSON config. Without Codex, replace `--mcp-server clickup` with a trusted `--mcp-command '["/absolute/path/to/bridge","--stdio"]'` using the server's actual arguments. Keep credentials out of arguments. Hand-written sources use a numeric workspace ID and either `mcp_server` or `mcp_command` in place of `token_env`.

The default profile uses the [official ClickUp tool interface](https://developer.clickup.com/docs/mcp-tools). Pulsar passes `workspace_id` to every call.

| Read tool | Purpose |
| --- | --- |
| `clickup_get_user` | Account ID for the default self-filter |
| `clickup_get_chat_channels` | Channel IDs and names |
| `clickup_get_chat_channel_messages` | Top-level messages by `channel_id` |
| `clickup_get_chat_message_replies` | Selected replies by parent `message_id` |

List tools accept `limit` and optional `cursor` and return `channels`, `messages` or `replies`, with `has_more` and `next_cursor`. Message pages must be newest first with stable `id`, millisecond `date`, `user_id` and digest `content`. Digests show sender IDs without additional member lookups. A missing continuation cursor when more pages are advertised stops the read. If access fails, check the registration, bridge login, workspace and selected read tools. Keep the route stopped until verified.

### Select channels and threads

With REST, a single visible workspace is selected automatically. Otherwise select a workspace by name or from discovery. Choose channels by name or discovery ID. Channel feeds contain top-level posts only. For a discussion, use thread discovery to choose a parent from the 50 newest posts per selected channel by UTC timestamp and stable post identifier. Each selected parent adds one independent feed under `threads` as `channelID/messageID`. Other threads, task comments, edits and reactions are outside coverage. A new thread does not automatically become tracked.

For example, an agent can run the following REST discovery sequence locally and pass an exact thread label from the third command to setup with `--thread`. The user can identify the discussion by channel and time.

```sh
pulsar-relay discover clickup
pulsar-relay discover clickup --workspace "Studio"
pulsar-relay discover clickup --workspace "Studio" --channel "Operations"
```

## Choosing a polling interval

Checked 17 December 2026. Use the linked provider pages for plan changes. Pulsar does not enforce a daily spending cap. The CLI defaults to two minutes for chat and five for GitHub. Override the chat default with `--interval` after estimating the load.

Count each selected channel, space, DM, group and tracked thread once. Estimate message reads per day as `feeds × active minutes per day ÷ interval in minutes`. Add inventory, account checks, extra pages, retries, setup, webhook wakes and other clients. Sum all routes. A poll can read every feed in a burst even when the daily average looks small.

### ClickUp daily allowance

[ClickUp MCP limits](https://help.clickup.com/hc/en-us/articles/20686299081879-ClickUp-AI-feature-availability-and-limits) apply per person across connected clients over 24 hours. Both plan generations also have per-minute API limits.

| New plan | Existing plan | MCP calls per person per 24 hours |
| --- | --- | ---: |
| Free Forever | Free Forever | 100 |
| Core | Unlimited | 300 |
| Business | Business | 1,000 |
| Business Plus | Business Plus | 2,500 |
| Enterprise | Enterprise | 25,000 new / 5,000 existing |
| Max | Everything AI Add-on | No daily MCP cap |

For one continuously running route, inventory normally refreshes on the first poll after 15 minutes. With one inventory page, one message page per feed and one identity check per process, the following estimates apply.

| Feeds | Interval | Message reads | Inventory + identity | Estimated calls/day |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 60m | 24 | 25 | 49 |
| 1 | 15m | 96 | 97 | 193 |
| 1 | 5m | 288 | 97 | 385 |
| 2 | 5m | 576 | 97 | 673 |
| 1 | 2m | 720 | 91 | 811 |

At two minutes the next scheduled refresh is typically at minute 16. These estimates exclude other clients, discovery during setup and extra pages. For one feed, consider 60m on Free Forever, 15m on Core or Unlimited, and 5m on Business if the remaining budget permits. For more feeds, recalculate. If the allowance is exhausted, pause polling until it resets. Use direct REST only when separately authorized.

### Per-minute and burst limits

- [ClickUp API](https://developer.clickup.com/docs/rate-limits) publishes requests per minute per token. Free Forever, Unlimited and Business allow 100, Business Plus 1,000, and Enterprise and Enterprise Plus 10,000. For plan names missing from that table, check the actual token limit. REST 429 responses can include `X-RateLimit-Reset`. Pulsar uses a retry or reset header when available.
- [Google Chat](https://developers.google.com/workspace/chat/limits) allows 3,000 message reads and a separate 3,000 space reads per project per minute. A space shares 15 reads per second across apps. For example, ten conversations every two minutes average five message reads per minute before overhead. Extra backend throttles can still apply.
- [GitHub GraphQL](github.md#cost-and-coverage) uses points. Measure a poll with `pulsar-relay status --route github` before extrapolating.

The default `refresh_seconds` is 900. The inventory limit is 100 pages and message reads request 50 rows per page. A bridge must surface `HTTP 429` in its MCP tool error for Pulsar to recognize throttling. The retry delay is at least 60 seconds for that signal. A daily allowance can take much longer to reset.

## Adapter compatibility

Reviewed 17 December 2026. The checks below cover read interfaces. They do not certify delivery to an individual destination.

| Adapter | Interface and verification |
| --- | --- |
| Google Chat | The external bridge uses [spaces.list](https://developers.google.com/workspace/chat/api/reference/rest/v1/spaces/list) and [spaces.messages.list](https://developers.google.com/workspace/chat/api/reference/rest/v1/spaces.messages/list). Live discovery, message paging and identity filtering were checked. See the [empty subject fallback](#google-chat). |
| ClickUp MCP | The [official server](https://developer.clickup.com/docs/connect-an-ai-assistant-to-clickups-mcp-server) is reached through a local stdio bridge. [Account, channel, message and reply tools](https://developer.clickup.com/docs/mcp-tools) worked in live reads. |
| ClickUp REST | [User](https://developer.clickup.com/reference/getauthorizeduser) and [workspace](https://developer.clickup.com/reference/getauthorizedteams) discovery use v2. [Channels](https://developer.clickup.com/reference/getchatchannels), [messages](https://developer.clickup.com/reference/getchatmessages) and [replies](https://developer.clickup.com/reference/getchatmessagereplies) use v3. The three Chat reads had no deprecated flag in the [v3 specification](https://developer.clickup.com/openapi/ClickUp_PUBLIC_API_V3.yaml). REST was checked against documentation and fixtures only. |
| GitHub | [GitHub CLI](https://cli.github.com/manual/gh_api) submits read-only GraphQL queries. The live schema check found no deprecated fields among 54 reviewed fields. See [GitHub breaking changes](https://docs.github.com/en/graphql/overview/breaking-changes). |
| Delivery | Check [destination prerequisites](destinations.md), especially the experimental Codex queue, Claude Code channel opt-in and Cursor webhook permissions. |

**MCP compatibility boundary.** Pulsar uses the [2025-11-25 initialization handshake](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle). Both tested bridges accepted it. The [2026-07-28 compatibility matrix](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning) classifies this handshake as legacy. A modern-only server requiring per-request metadata will fail initialization. Use a bridge that supports the handshake and test discovery before cutover. Pulsar does not yet negotiate both protocols.
