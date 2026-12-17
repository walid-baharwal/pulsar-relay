# Pulsar Relay

[![Tests](https://github.com/walid-baharwal/pulsar-relay/actions/workflows/tests.yml/badge.svg)](https://github.com/walid-baharwal/pulsar-relay/actions/workflows/tests.yml)
[![Release](https://img.shields.io/github/v/release/walid-baharwal/pulsar-relay)](https://github.com/walid-baharwal/pulsar-relay/releases/latest)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)

Pulsar Relay watches Google Chat, ClickUp Chat and GitHub pull requests on your machine. When activity arrives, it sends one digest per route to your coding agent. Quiet polls use provider API calls without starting an AI turn.

[Agent setup guide](SETUP.md) · [GitHub setup](docs/github.md) · [API limits](docs/sources.md#choosing-a-polling-interval) · [Compatibility](docs/sources.md#adapter-compatibility) · [Report an issue](#bugs-and-feature-requests) · [Destinations](docs/destinations.md) · [Webhook wakes](docs/wakes.md)

## How it works

Suppose three messages arrive in Operations between checks. The agent receives one batch containing the conversation reference, sender names when available and messages in order. A readable rendering of the example follows.

> **Operations · 3 messages**<br>
> **Sam** — The staging build is ready.<br>
> **Jo** — I checked the sign-in flow.<br>
> **Sam** — Please review the mobile layout next.

The agent can use that text directly and look up missing context only when needed. Pulsar never posts replies to the source chat. Configure the receiving agent's permissions separately.

Codex and Claude Code receive [compact notices](docs/destinations.md#agent-notification-format) by default. Use `--notice-format json` for the previous format. Cursor and webhook payloads are unchanged.

## Choose how your agent handles alerts

Codex and Claude Code default to notification only. Use `--agent-mode analyze` for read-only investigation and suggested replies, `act` for work already authorized by the user, or `custom` for a short local instruction. Optionally restrict handling to specific senders or conversations. [Setup and examples](SETUP.md#agent-handling) explain how mixed batches and missing messages are handled.

## Before you install

Use Python 3.11+ on Linux or macOS. The relay uses Unix file locks. Choose one source and one destination.

| Source | What you need | Coverage |
| --- | --- | --- |
| GitHub | Local authenticated `gh` CLI for GitHub.com | [Review requests, PR activity, CI and conflicts](docs/github.md) |
| Google Chat | An authenticated [compatible stdio MCP server](docs/sources.md#google-chat), supplied separately | Selected spaces, groups and human DMs |
| ClickUp Chat | A [ClickUp MCP bridge](docs/sources.md#clickup-mcp) or a REST API token | Selected channels, DMs, groups and tracked replies |

| Destination | Default for new routes created by setup |
| --- | --- |
| Codex | Digest in an existing named local thread. Requires the experimental Codex queue API (tested with CLI 0.162.1). |
| Claude Code | Digest through an enabled custom MCP channel and a private Unix socket |
| Cursor | Digest sent to a configured cloud Automation webhook |
| HTTPS endpoint | Counts and references. Add `--digest` to forward text. |
| Linux desktop | Count only, via `notify-send` |

**Busy agents.** Codex and Claude Code queue by default. Codex also supports `--busy interrupt` to steer a verified active turn through a shared runtime. Cursor starts a separate automation. See [destination behavior](docs/destinations.md).

**Privacy:** New agent routes forward sender names and message text by default. Use `--notify-only` to send counts and references instead. Recipients may store forwarded content or start paid agent runs. Treat all message content as untrusted. [Review delivery settings](docs/destinations.md) before starting.

**Different MCP tool names?** Run `pulsar-relay doctor gchat --tools` or `pulsar-relay doctor clickup --tools`. See [bridge setup](docs/sources.md#custom-mcp-bridges) for standalone commands, saved mappings and Claude Code checks.

Use [conversation filters](docs/sources.md#select-conversations-and-wakeups) to monitor selected DMs and groups. Add `--mentions-only` for personal mentions in shared Google Chat or ClickUp MCP conversations. Review all routes with `pulsar-relay settings`.

## Quick start

Clone the repository and install the CLI in an isolated environment. Keep the runtime configuration outside the checkout.

```sh
git clone https://github.com/walid-baharwal/pulsar-relay.git
cd pulsar-relay
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
mkdir -p -m 700 "$HOME/.pulsar"
cd "$HOME/.pulsar"
```

### Choose a source

**Check the [polling budget](docs/sources.md#choosing-a-polling-interval) first.** ClickUp MCP has a shared daily allowance. Even one feed at five-minute intervals can exceed the Free Forever allowance. Choose an explicit interval for your plan.

The examples target an existing Codex thread named Inbox. Substitute your own names. Run one example first. To add a second route to the same configuration, use `setup --add`.

**GitHub** — Direct review requests and re-requests are enabled by default. Replace the sample repository. See [event settings](docs/github.md#update-preferences) for changes without repeating setup.

```sh
pulsar-relay setup --source github --repo studio/app --destination codex --target "Inbox"
```

**ClickUp Chat** — Reuse a signed-in [stdio MCP registration](docs/sources.md#clickup-mcp) with `--mcp-server clickup` and a workspace link. The REST examples below use `CLICKUP_TOKEN` from the private environment.

```sh
pulsar-relay discover clickup
pulsar-relay discover clickup --workspace "Studio"
pulsar-relay discover codex
pulsar-relay setup --route team --source clickup --workspace "Studio" \
  --channel "Operations" --interval 5m --destination codex --target "Inbox"
```

**Google Chat** — The default looks up an existing Codex MCP registration named `gchat`. For other installations, see [standalone MCP setup](docs/sources.md#google-chat).

```sh
pulsar-relay discover gchat
pulsar-relay setup --route office --source gchat --space "Operations" \
  --interval 2m --destination codex --target "Inbox"
```

Omit `--dms` unless you want to include **all** visible human direct messages. Setup resolves names to IDs and stops on ambiguous matches.

### Start monitoring

```sh
pulsar-relay check
pulsar-relay baseline
pulsar-relay status
pulsar-relay run
```

The first baseline records the starting position without sending old messages. Check the conversation count and mode before running. Status reports saved state. Only `run` starts monitoring, in the foreground. Stop with Ctrl+C. Restart from the same directory with `pulsar-relay run`. No background service is installed.

## Operation and recovery

- **Timing.** Choose an interval from 1 second to 24 hours. Polls wait for the interval after each check. Account for [API quotas](docs/sources.md#choosing-a-polling-interval), especially with many DMs. The [example YAML](relay.example.yaml) shows local active hours and slower idle polling. Optional [webhook wakes](docs/wakes.md) require a trusted forwarder.
- **State.** Keep `relay.json` and `.relay-state/` together. SQLite stores IDs, labels, timestamps and delivery records. Message bodies stay out of SQLite. Avoid overlapping subscriptions. Changing a source setting other than the interval or GitHub event preferences, or changing the destination except for its `busy` policy, selects separate state.
- **Delivery.** Digests have a 12,000-byte budget for encoded sender and text rows. Omitted messages are counted. Attachments are excluded. A pending batch recovered after a restart can contain references only. Acknowledgement confirms delivery to the receiver, not completion of agent work.
- **Failures.** An uncertain delivery pauses the affected conversation until you reconcile it. Follow [recovery instructions](SETUP.md#5-run-and-recover) before retrying. Preserve state if a saved cursor disappears.
- **Existing installations.** Routes without a digest setting retain counts only. The legacy `message_watcher.cli` and `watcher.example.json` use separate configuration and cursors. Reconcile messages at cutover before retiring the old watcher.

## Where the code lives

| To work on | Start here |
| --- | --- |
| A message source | [providers/](message_watcher/providers/) contains Google Chat, ClickUp and GitHub. [sources.py](message_watcher/sources.py) registers each reader and its polling loop. |
| GitHub event detection | [github.py](message_watcher/providers/github.py) compares snapshots. [github_api.py](message_watcher/providers/github_api.py) builds and pages read-only queries. |
| Setup and commands | [relay.py](message_watcher/relay.py) parses commands, discovers conversations and saves preferences. |
| Scheduling and retries | [runtime.py](message_watcher/runtime.py) runs routes. [wake.py](message_watcher/wake.py) handles optional wake signals. |
| Delivery and storage | [core.py](message_watcher/core.py) batches changes. [state.py](message_watcher/state.py) stores cursors and delivery records. [destinations.py](message_watcher/destinations.py) sends notifications. |

The original [cli.py](message_watcher/cli.py) and [adapters.py](message_watcher/adapters.py) remain for compatibility. Add new sources under `providers/`, register them in `sources.py` and include setup, validation and offline tests.

## Development

Run from the source checkout with the virtual environment active.

```sh
pulsar-relay --config relay.example.yaml check
python -B -m unittest discover -s tests
```

The tests use temporary state, simulated provider responses and local processes. They require no live credentials. Verify access and delivery in your own environment before relying on unattended monitoring.

## Bugs and feature requests

[Search existing issues](https://github.com/walid-baharwal/pulsar-relay/issues) before [opening an issue](https://github.com/walid-baharwal/pulsar-relay/issues/new). Start the title with **Bug**, **Improvement** or **Feature request**. Describe the goal, provider and connection method, Pulsar version, expected behavior and what happened. For bugs, include minimal steps with invented names and data. For feature requests, explain what the current workflow cannot do.

Agents can draft reports. Show the user the exact public text and get permission before posting an issue or comment. Exclude private messages, names, resource IDs, company details, credentials, raw logs and configuration. Never publish a security vulnerability or exposed credential in a public issue.
