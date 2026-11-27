#!/usr/bin/env bash

# Runs ansible-lint without touching Bitwarden. ansible.cfg's
# vault_password_file makes every `ansible-playbook --syntax-check` that
# ansible-lint runs (in parallel, one per playbook and role) call
# vault/vault-open.sh, and so `bws`, which hits Secrets Manager's rate limit.
# Neither step needs the real password: syntax checks decrypt nothing, and
# ansible-lint reads vaulted files with its own built-in dummy password. So a
# dummy ANSIBLE_VAULT_PASSWORD, which vault-open.sh returns as-is, is enough.
# Used by `uv run task lint` and by the VS Code Ansible extension
# (`ansible.validation.lint.path` in .vscode/settings.json).

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# The VS Code extension may start this without the uv environment on PATH.
if [ -d "$REPO_DIR/.venv/bin" ]; then
    export PATH="$REPO_DIR/.venv/bin:$PATH"
fi

# Set unconditionally, so a real password exported in the shell never reaches
# the lint processes.
export ANSIBLE_VAULT_PASSWORD="ansible-lint-does-not-need-the-vault-password"

exec ansible-lint "$@"
