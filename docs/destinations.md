# Choosing a destination

Use one of these objects as the destination. Start with desktop for a local trial. Switch to an agent only after confirming the account, audience and potential run costs. A successful delivery confirms a handoff. It does not confirm that an agent read the messages or finished a task.

Agent notices contain a batch ID and each event's ID, provider, conversation ID, latest message ID and count. Setup defaults to digests for Codex, Claude Code and Cursor. Choose `--notify-only` to exclude labels and text. Generic webhooks default to counts and references. With [digest mode](../SETUP.md#1-ask-how-notifications-should-arrive), each event adds a conversation label and a messages array of sender (from) and text pairs. An omitted count and oldest reference flag incomplete coverage. Enable this only for an approved destination. Desktop supports counts only. IDs can still identify private conversations. Only use approved endpoints. Configure the receiver to treat all metadata and retrieved messages as untrusted data, use the supplied messages directly and fetch only missing context and never send replies or make changes based on a notification alone.

## Linux desktop

```json
{"provider":"desktop"}
```

Run in the signed-in desktop session with `notify-send` available. The banner shows only a count. It does not start an AI turn.

## Codex

```json
{"provider":"codex","thread_id":"EXISTING_THREAD_ID"}
```

Have the setup agent identify a dedicated local thread from the chosen chat link or a read-only thread listing. Match the title and account, resolving any ambiguity with the user. Run the relay continuously with the signed-in `codex` binary on PATH. A one-shot process may exit before the turn finishes.

The [Codex app server](https://developers.openai.com/codex/app-server/) receives one turn per batch without model or reasoning overrides. The relay checks status and skips busy threads. A private app server may not see another process working on the same thread, so avoid sharing this thread with other active sessions. A turn receipt confirms that the turn started.

## Cursor Automations and other HTTPS receivers

```json
{"provider":"cursor","url_env":"CURSOR_TRIGGER_URL","token_env":"CURSOR_TRIGGER_TOKEN"}
```

Choose an existing approved [Cursor Automation](https://cursor.com/blog/automations) with a webhook trigger. Check the repository, branch, instructions and execution permissions. This starts a cloud automation, separate from any open IDE conversation. Store its generated HTTPS URL and raw bearer token in the relay process environment through a secret manager. Omit the word `Bearer` from the token. Never paste these values into chats or config.

```json
{"provider":"webhook","url_env":"ALERT_URL","token_env":"ALERT_TOKEN"}
```

The generic webhook accepts the same settings. Omit `token_env` only for receivers using another means of authentication. Both send an HTTPS JSON POST without following redirects. A sample body with shortened IDs follows.

```json
{"event_id":"batch123","events":[{"id":"event45","provider":"gchat","conversation":"spaces/example","latest":"messages/example","count":2}]}
```

The `Idempotency-Key` header equals the batch ID. Deduplicate by individual event ID as retries may regroup events. Return 2xx only after accepting the work. Inspect the receiver's records before retrying a delivery with an uncertain outcome. A receiver may ignore idempotency headers.

## Claude Code custom MCP channel

```json
{"provider":"claude_code","socket_path":"/absolute/private/directory/relay.sock"}
```

Use a Unix host and a Claude Code session that supports and explicitly enables [custom channels](https://code.claude.com/docs/en/channels-reference). Check account and organization policy first. Ordinary MCP registration alone does not enable channel events. If custom channels are unavailable, use desktop or an approved webhook.

1. Create a short, private directory such as `mkdir -p -m 700 "$HOME/.pulsar"`. Use the expanded absolute path on both sides.
2. Register this local stdio MCP server with Claude Code, substituting the Python executable from the environment where Pulsar Relay is installed and the actual socket path.

   ```json
   {"mcpServers":{"pulsar-relay":{"command":"/absolute/venv/bin/python","args":["-m","message_watcher.claude_channel","--socket","/absolute/private/directory/relay.sock"]}}}
   ```

3. Enable the custom channel for that session following Anthropic's current opt-in instructions. Start Claude Code first. Use only one session per socket. If a crash leaves a socket behind, confirm no instance is running before choosing a new private path or cleaning up the stale socket.

The bridge exposes no tools. It acknowledges after flushing a channel notification to MCP stdout, which cannot confirm client-side display or processing. The socket accepts packets up to 64 KiB. Treat local processes running under the same user as trusted.
