# auto-status

A local launchd job that watches **my Jira tickets** and **my own GitHub PRs** and sends a macOS notification when something changes. Built like `~/.auto-review` and `~/.auto-plan`.

It only reads: it never writes to Jira or GitHub, and it doesn't run Claude.

## How it works

Every 10 minutes launchd runs `run.sh`, which loads `env` and runs one cycle of `auto_status.py`:

1. **Jira:** runs `jql` from `config.toml` (my GEEK tickets that aren't Done, plus Done ones updated in the last 3 days). The newest comment is re-read only when a ticket changed.
2. **GitHub:** one GraphQL search for my open PRs in `repos`. For each PR it gets reviews, CI checks, mergeability and open review threads.
3. **Compare** with `state.json` and notify about:
   - a ticket moving to another status, a new comment from someone else, a ticket assigned to me or taken off me
   - a new review (approved, changes requested or commented), CI turning red or back to green, a new merge conflict, a PR merged or closed

The first run only saves a baseline and sends one "Watching…" alert. Clicking an alert opens the ticket or PR (needs `terminal-notifier`). If Jira or GitHub can't be reached, it alerts once and keeps the last snapshot, so nothing is announced twice.

## Commands

```sh
work-status            # my tickets and PRs right now (⚠️ = needs me: changes requested, CI failing, conflict, open threads)
work-status --local    # same, from state.json only (no network)
~/.auto-status/run.sh  # one cycle, as launchd runs it
```

- **Pause:** `touch ~/.auto-status/PAUSE` (remove it to resume).
- **Stop:** `launchctl unload ~/Library/LaunchAgents/com.fil.auto-status.plist`.
- **Logs:** `tail -f ~/.auto-status/logs/$(date +%F).log`.
- **Mute an alert type:** set its `notify_*` key to `false` in `config.toml`.

## Files

| Path | Purpose |
| --- | --- |
| `auto_status.py` | Everything: fetch, compare, notify, `status` |
| `run.sh` | launchd entry point; sets `PATH` and sources `env` |
| `com.fil.auto-status.plist` | launchd agent (every 600 s, and at load) |
| `config.toml` | JQL, repos, GitHub account, which alerts are on |
| `env` | `export JIRA_API_TOKEN=...` (not in git) |
| `state.json` | Last snapshot of tickets and PRs (not in git) |
| `logs/` | Daily logs and `launchd.log` (not in git) |

`work-status` lives in `~/.local/bin` (not in git; recreate it on a new machine):

```sh
printf '#!/bin/sh\nexec /bin/zsh ~/.auto-status/run.sh status "$@"\n' > ~/.local/bin/work-status && chmod +x ~/.local/bin/work-status
```
