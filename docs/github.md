# GitHub pull request notifications

Pulsar uses the local GitHub CLI to read GitHub.com through GraphQL. It uses the account available to the process running `gh`, including any environment credential override. No GitHub token goes in the relay configuration. A separate GitHub App, webhook registration and administrator access are unnecessary for polling.

## Start with direct review requests

In a private working directory, check the intended account and choose a destination already authorized to receive the repository information.

```sh
gh auth status --hostname github.com
pulsar-relay discover github
pulsar-relay setup --source github --repo studio/app --interval 5m --destination codex --target "Inbox"
pulsar-relay check
pulsar-relay baseline --route github
pulsar-relay status --route github
```

`pulsar-relay discover github` lists features offline. For private repositories verify the service account can read the selected repository with `gh repo view OWNER/REPO --json nameWithOwner`. Check [environment overrides](https://cli.github.com/manual/gh_help_environment) such as `GH_TOKEN` and `GITHUB_TOKEN` if the account differs. Keep authentication output private.

Replace the sample repository and chat name. For an existing JSON configuration add `--add` to setup. If GitHub CLI is not authenticated, sign in using `gh auth login --hostname github.com`. Use a new route and baseline for a different account. A detected account change stops that poll before delivery.

By default the first snapshot silently records current requests. The first and repeated direct review requests are the only enabled categories. A new request on an old PR qualifies. An ordinary PR comment does not create a review request. Run `pulsar-relay run --route github` when ready. To monitor all configured routes together use a single `pulsar-relay run` process.

### Choose what to monitor

- Select one kind of scope. Repeat `--org studio`, `--repo studio/app` or `--pr 'studio/app#42'` for more entries of that kind. PR filters narrow the results from the selected repositories. Without a scope the search spans accessible repositories, potentially including private work.
- To replace the default event list, pass `--event NAME` once per desired event. For team requests include `--team studio/web --event team_review_requested`. Select only teams the user wants to monitor.
- Use `--notify-only` for references and counts. The reference includes the PR URL, which can reveal repository names. Digests include titles, actors when available and excerpts of up to 800 characters per comment or review. The overall digest size limit still applies.

| Event | Trigger |
| --- | --- |
| `review_requested` | First direct request to your account on a currently pending PR |
| `review_requested_again` | A distinct later request to you on the same PR |
| `team_review_requested` | A new pending request to a selected team, including repeats |
| `review_received` | A submitted COMMENTED review on your PR |
| `approvals`, `changes_requested` | Submitted approval or changes requested on your PR |
| `comments` | Conversation comments and inline comments attached to newly submitted reviews on your PR |
| `mentions` | Literal @username mentions in newly created PR descriptions, comments or reviews returned by GitHub mention search |
| `ci_failure`, `ci_success` | Aggregate check status reaches failure/error or success on your open PR, tracked by head commit and state |
| `merge_conflicts` | GitHub reports a conflict on your open PR. Unknown preserves the previous known state. |
| `merged`, `closed` | Your PR was merged or closed without merging |

The authored-PR events keep their ownership filter even with an explicit PR scope. The relay skips your own comments and reviews. A comment that is also a mention produces one item. PR links group changes in the same delivery batch.

## Update preferences

```sh
pulsar-relay settings
pulsar-relay enable github.ci_failure github.comments github.merge_conflicts
pulsar-relay disable github.comments
pulsar-relay interval github 10m
pulsar-relay settings --route github
```

Use `--route NAME` for changes when several GitHub routes exist. These commands update generated JSON. For YAML or a shared source, edit the source's `features` list and `interval` directly. See [example YAML](../github.example.yaml). The running worker reads preferences at the next scheduled check. A change during a poll takes effect after that poll. Newly enabled categories establish a silent baseline. Allow a poll to observe a disabled category before re-enabling it. Existing queued deliveries are preserved. Changing scope or destination requires a restart and may require a fresh baseline.

An empty `features: []` disables all GitHub reads for the route. Other providers keep running. Shared fields are fetched once when another enabled event needs them. For example, inline comments require review IDs even when standalone review alerts are off.

## Cost and coverage

[GitHub GraphQL limits](https://docs.github.com/en/graphql/overview/rate-limits-and-query-limits-for-the-graphql-api) normally allow 5,000 primary points per hour for an authenticated user. Other clients share the allowance. Some authentication methods have different budgets. The separate secondary limit is 2,000 GraphQL points per minute with different accounting. Concurrency, compute and node limits also apply.

A direct review-request poll measured one primary point in a live check with no pending requests. At that cost, five-minute polling uses about 12 points per hour and ten-minute polling about six. At three points per poll the estimates rise to 36 and 18. Actual cost depends on enabled features and pagination.

Use `status --route github` to see the last successful poll's GraphQL points and remaining account budget. Multiply measured points by the poll frequency for an estimate. The relay requests only the enabled groups, batches searches, pages older results when needed and fetches inline comments for fresh reviews in batches. It pauses near the quota reset and backs off on throttling.

This is periodic observation. Requests that disappear between polls, short-lived CI transitions, edited mentions and late indexing can escape detection. A five-minute overlap helps with indexing delays. Search results over 1,000, inconsistent page counts or GraphQL errors leave the last snapshot intact. Narrow the scope if a search is too large. This integration does not read the GitHub notifications inbox, publish reviews or modify PRs.

[GitHub search filters](https://docs.github.com/en/search-github/searching-on-github/searching-issues-and-pull-requests) · [GraphQL limits](https://docs.github.com/en/graphql/overview/rate-limits-and-query-limits-for-the-graphql-api)
