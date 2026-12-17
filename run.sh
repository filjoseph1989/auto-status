#!/bin/zsh
# launchd entry point. launchd doesn't read ~/.zshrc, so JIRA_API_TOKEN goes in ~/.auto-status/env:
#   export JIRA_API_TOKEN=...
export PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$HOME/.local/bin
[[ -f $HOME/.auto-status/env ]] && source $HOME/.auto-status/env
exec /usr/bin/env python3 $HOME/.auto-status/auto_status.py "$@"
