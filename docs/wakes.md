# Optional webhook acceleration

Polling works on its own. A wake asks the relay to check a route early. The relay ignores the payload and reads the provider again. This prevents webhook contents from becoming agent instructions.

1. Choose a long fallback interval such as 10m. Add `--wake-token-env PULSAR_TEAM_WAKE` during setup or set `wake_token_env` on the named route. Give the local relay and trusted forwarding service the same private random token of at least 32 characters. Use a distinct token per route.
2. Continuous run listens on IPv4 loopback only, default port 8787. Set top-level `listen_port` to change it. Send an empty POST to `http://127.0.0.1:8787/wake/team` for a route named team. Include the header `Authorization: Bearer <token>`. A 202 means the wake was queued. A 403 means wrong token or route.
3. Connect a provider only through a trusted forwarding service. Verify provider authenticity, scope, event type and replay protection there. Forward an empty request locally. Keep the local port private. Never put secrets into URLs.
4. [Google Workspace Events](https://developers.google.com/workspace/events/guides/events-chat) uses Cloud Pub/Sub. An authorized subscriber can forward matching notifications and must manage subscription renewal. For [ClickUp Chat webhook Automations](https://help.clickup.com/hc/en-us/articles/30402042482839-Create-a-Chat-webhook-Automation), check plan support and configure an authenticated HTTPS receiver. Some events may lack a trigger. Cloud registrations, public tunnels and subscription renewals are outside this package.

A burst of wakes collapses into a single check after the route's batch_window, default 5s. Wakes respect active hours and failure cooldowns. A wake can cost one full route poll. Scope each route narrowly and keep the fallback poll for lost events.
