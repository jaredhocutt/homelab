# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

Ansible project for managing a personal homelab. Almost all logic lives in a single in-tree collection (`jaredhocutt.homelab`); the playbooks in `playbooks/` just stitch its roles together per host.

## Environment

- Python is managed with **uv** (`pyproject.toml` / `uv.lock`); `requires-python = ">=3.12,<3.13"`.
- `uv sync` installs both runtime and dev dependencies (ansible-core, ansible-lint, molecule, taskipy, etc.).
- Run everything through `uv run …` so the pinned ansible-core / collection requirements are used.
- Galaxy collection dependencies are pinned in `collections/requirements.yml`; install with `uv run ansible-galaxy collection install -r collections/requirements.yml`.
- The control node must be macOS or Linux (including WSL2 on Windows) — ansible-core does not run natively on Windows. On WSL2, keep the repo inside the Linux filesystem (`~/...`), not `/mnt/c/...`, so file modes and performance behave.
- Required outside of uv: the `bws` CLI and `jq` (vault password), `skopeo` (`check-image-tags`), `podman` (molecule), and GNU sed — `gsed` via `brew install gnu-sed` on macOS.
- `BWS_ACCESS_TOKEN` and `BWS_ORGANIZATION_ID` must be in the environment. Everything secret-related depends on them; the `bws` CLI needs only the token, since it is org-scoped, but the `jaredhocutt.homelab.bws` lookup needs both.
- The vault password is the BWS secret `ansible_vault_password`, fetched by `vault/vault-open.sh` (see the script for how). `ANSIBLE_VAULT_PASSWORD` overrides the lookup; `ANSIBLE_VAULT_SECRET_NAME` overrides the secret name.

## Common commands

Always run from the repo root unless noted.

- Run a playbook: `uv run ansible-playbook playbooks/apps.yml`. There is one playbook per host:
  - `apps.yml` and `pta.yml` run `server_setup`, then the foundation apps (`traefik`, plus `authentik` on apps), then the apps.
  - `edge.yml` provisions the DigitalOcean droplet, then deploys to it (see below).
  - `router.yml` manages pfSense DNS resolver entries (tag `pfsense_dns`; `pfsense_dns_resolver` writes `pfsense_dns_hosts` onto pfSense's entries by position and never clears the aliases of an entry that gets none, so keep the list sorted by `host` as pfSense sorts it on save) and HAProxy backends and their servers (tag `pfsense_haproxy`). pfsensible.haproxy has no modules for frontends, ACLs, actions, certificates or settings, so those stay manual in the pfSense UI. `pfsense_haproxy_backend` sets every backend option on each run, so an option left out of the vars is cleared; to remove a backend, delete its frontend ACL and action first, then set `state: absent`. Each backend server is named after the host it runs on (`node04`, `apps`, `jared-desktop`), so HAProxy logs and alerts read `<backend>/<host>`; the module finds servers by name, so a rename is the new name followed by the old one with `state: absent`, and the absent entry is dropped after the run.
  - `kickstart.yml` runs against all hosts, but renders each host's kickstart file on localhost.
- Target one role on a host: append `--tags <role_name>` (every role import in the playbooks is tagged with the role's short name).
- Limit to a host: `--limit <host>` (hosts defined in `inventory/hosts.yml`).
- Lint: `uv run task lint` (takes `ansible-lint` arguments, e.g. a path). Never run bare `ansible-lint`: it calls `bws` once per parallel syntax check and hits Bitwarden's rate limit (see `scripts/ansible_lint.sh`).
- Edit a vault file: `uv run task vault-edit <path>` (uses `$EDITOR`; set it inline to override, e.g. `EDITOR='code --wait' uv run task vault-edit <path>`).
- Check for newer container image tags: `uv run task check-image-tags [<file-or-dir>]`, e.g. `inventory/host_vars/apps` to check every app file (with no argument, an interactive picker over the `host_vars` / `group_vars` entries; reads `*_image_tag:` lines whose trailing comment is a `skopeo list-tags … | jq …` pipeline, and reports each update's `file:line`).
- Open all files for a role in VS Code: `uv run task open-role-files <role>`.
- Scaffold a new role by copying an existing one: `uv run task duplicate-role <existing_role> <new_role>` (both arguments required). `/new-role` lists the cleanup the script leaves to you.
- Run molecule tests for a role: `uv run task molecule test -s <role_name>` (changes cwd into the collection). The `default` scenario is an empty placeholder that molecule's shared-state lookup needs; there's nothing to run in it. Molecule uses the **podman** driver, so a running Podman is required. Instances share the `molecule-image-cache` volume as a read-only image store, and a molecule-only `podman pull` wrapper fills it, one instance at a time, and retries downloads that stall (under parallel load, Podman machine's gvproxy wedges connections forever); see `extensions/molecule/files/podman-pull-cache`. So images download once across runs and scenarios; `podman volume rm molecule-image-cache`, with no instance running, re-pulls moving tags such as `latest`. Different scenarios can run in parallel; the same scenario can't run from two checkouts at once, since its instance name and molecule's state dir (`~/.ansible/tmp/molecule.*.<scenario>`) depend only on the scenario name.

## Architecture

### Collection layout

The collection at `collections/ansible_collections/jaredhocutt/homelab/` is where all reusable code lives:

- `roles/<app>/` — one role per deployable service (audiobookshelf, authentik, traefik, pangolin, etc.). The root-level playbooks are thin orchestrators that `import_role` these by FQCN (`jaredhocutt.homelab.<role>`).
- `plugins/lookup/` — three custom lookups that roles depend on heavily:
  - `bws` — pulls secrets from Bitwarden Secrets Manager. Used everywhere a credential is needed, including in `inventory/hosts.yml` to resolve `ansible_host` IPs and in playbook `environment:` blocks (e.g. `CLOUDFLARE_TOKEN`, `DIGITALOCEAN_TOKEN`).
  - `container_config` — generates `env`, `secrets`, `volumes`, `labels`, and `quadlet_options` arguments for `containers.podman.podman_container` from role variables. Roles call it as `lookup('jaredhocutt.homelab.container_config', 'env'|'secrets'|'volumes'|'labels'|'quadlet_options')` rather than building those dicts inline.
  - `traefik_labels` — generates Traefik router/service/middleware labels for container-based services. Every role except `authentik` (which serves the forward-auth outpost, so it can't sit behind it) passes `auth=<role>_traefik_auth` (default `false`) and `noauth_paths=<role>_traefik_noauth_paths` (default `[]`), so putting a service behind Authentik forward-auth, with bypass paths for APIs or webhooks, is an inventory change. The noauth router strips client-supplied `X-Authentik-*` headers; never hand-roll these labels in inventory. Every call also passes `network=<role>_traefik_network`, which the lookup requires (see the proxy network rule below).
- `extensions/molecule/` — molecule scenarios, one directory per role. Shared config lives in `extensions/molecule/config.yml`, `prepare.yml`, and `Dockerfile.j2`; per-role `molecule.yml` files inherit from these and add overrides only when needed. **The `newt` role is the canonical reference scenario** (chosen for its simplicity) — copy it when adding new tests.

### Role pattern

Roles deploy services as **Podman Quadlet** units (not docker-compose, not raw systemd). The recurring pattern in a role's `tasks/main.yml`:

1. `containers.podman.podman_image` — pull `{{ <role>_image }}:{{ <role>_image_tag }}`.
2. `containers.podman.podman_secret` — register secrets from `<role>_secrets_combined`; this task must have `no_log: true` (right after `become: true`, before `loop:`) so secret values never hit the log. It `notify`s every handler in the role (`notify:` before `become: true`): `podman_secret` replaces a secret whose value changed, but the quadlet file doesn't change, so without this the containers keep the old value.
3. `containers.podman.podman_container` with `state: quadlet` and `quadlet_file_mode: "0600"` — uses the `container_config` lookup to assemble env/secrets/labels/quadlet_options from role vars, and `notify`s a `Restart <name>` handler (`notify:` line before `become: true`).
4. `meta: flush_handlers` to apply changes immediately.

**Sidecars** (postgres, redis, etc.) each get their own `Create <container> container` task with `container=<container>` on the `container_config` lookup calls, their own `Restart <container> for <name>` handler (also added to the secrets task's `notify` list), and their own `<role>_<container>_container_{env,secrets,labels,quadlet_options}[_defaults]` variables, mirroring the main container's unsuffixed set.

**Dependencies.** The `<role>_name` container is the app's control unit: `systemctl stop <role_name>` stops every container in the role, and `systemctl start <role_name>` starts them all. Each container's ties go straight in `<role>[_<container>]_container_quadlet_options_defaults` (newt, cloudflared and socket_proxy, whose ties depend on the network mode, pick from `<role>_quadlet_options_depends_<mode>` lists):
- A container the main one needs (a sidecar: postgres, redis, mariadb, meilisearch, a browser) is started by the main container's `Requires=`/`After=` on it, and gets `PartOf=<role_name>.service` so a stop reaches it too. postiz's temporal-postgres and temporal-elasticsearch, which hang off postiz-temporal, are `PartOf=` postiz as well.
- A container that needs the main one (bar-assistant's salt-rim, paperless-ai, n8n's worker, every newt, cloudflared and container-mode socket_proxy instance) has `Requires=`/`After=` on it, which stops it with the main one, and `[Install]` `WantedBy=<role_name>.service`, so a start brings it back. Further down a chain, it depends on the unit above it instead (n8n's runners on the worker).
- A container with no tie to the main one gets both `PartOf=` and `WantedBy=` (immich's machine learning, and dozzle's bridge-mode socket proxy, which also has `Before=`).

`PartOf=` passes restarts as well, so restarting the app (its handler, on an image or config change) restarts its sidecars too. systemd has no stop-only option: `StopPropagatedFrom=` behaves the same (tested on systemd 258). In a role whose containers are all suffixed, one of them is the control unit: `authentik-server` (postgres `PartOf=` it, the worker `PartOf=` and `WantedBy=` it) and `rustdesk-hbbs` (hbbr `PartOf=` it). Quadlet merges any `WantedBy=` with the common `WantedBy=multi-user.target`.

**Volumes** follow the secrets pattern, so a host can add mounts (media, shared NFS) the role never assumes. `vars/main.yml` lists the role's own volumes as `{name, options}` entries in `<role>_volumes_defaults` (a list, since Ansible doesn't template dict keys); `<role>_volumes_combined` appends the inventory's `<role>_volumes` and drives the create loop and destroy. Each container's mounts are `<role>[_<container>]_container_volumes_defaults` plus the inventory's `<role>[_<container>]_container_volumes`, merged by the lookup's `volumes` type. Host-wide shared volumes are `shared_volume_<name>` / `shared_volume_<name>_options` in the host's `common.yml`. Every container task passes `volumes: "{{ lookup('jaredhocutt.homelab.container_config', 'volumes'[, container='<container>']) }}"`, even with no default mounts, and every role has the `Create volumes` task, even when its list is empty. Host paths go in the same `_container_volumes_defaults` lists; the Podman socket never does (see Podman API access below).

Reference quadlet-managed volumes as `<volume_name>.volume:/path`, never `<volume_name>:/path`: the suffix makes Quadlet add `Requires=`/`After=` on the volume's service, without which startup ordering breaks across a reboot or `daemon-reload`.

**Traefik networks.** Apps routed by Traefik never share a network. Each role defines `<role>_traefik_network: "{{ <role>_name }}-proxy"` and, right after creating its own network, runs `include_role` of `jaredhocutt.homelab.traefik` with `tasks_from: attach` (no `.yml`, or the argument spec isn't checked), `vars: {traefik_attach_network: "{{ <role>_traefik_network }}"}` and `when: <role>_traefik_enable`. `attach` creates the network (`internal`, `isolate`), adds it to Traefik via the drop-in `traefik.container.d/network-<network>.conf`, and connects the running container. Every container with Traefik labels joins `<role>_traefik_network ~ '.network'` and passes that network to `traefik_labels`; sidecars stay on `<role>.network` only. `destroy.yml` runs `tasks_from: detach` with the same `vars` and `when`, after destroying containers and before destroying its own network. Apps reach each other through Traefik by hostname, not container name. Traefik stays label-based; the file provider is only for non-container services such as backrest.

**Certificates.** Traefik serves one wildcard certificate per host, keeping hostnames out of certificate transparency logs: `websecure` enables TLS with no resolver, and the role's `tls.yaml` sets an ACME `defaultGeneratedCert` for `traefik_tls_default_cert_domain` and its wildcard, from `traefik_tls_default_cert_resolver` (`letsencrypt` on apps and pta, defined in `traefik_command`). Never set a `certresolver` on a router or entrypoint. A host outside the domain goes in `traefik_tls_default_cert_extra_sans`.

**`tasks/destroy.yml`** reverses `main.yml` exactly; keep it in sync whenever `main.yml` gains or loses a container or volume. Stop each service (containers and network), destroy containers, destroy secrets (`no_log: true`), detach Traefik, destroy the network, remove the quadlet files (`.container` and `.network`), destroy volumes, reload systemd. Volumes go last, after the quadlet files, because destroying them runs `include_role` of `jaredhocutt.homelab.podman` with `tasks_from: destroy_volumes` and `podman_destroy_volumes: "{{ <role>_volumes_combined | map(attribute='name') | list }}"`, which skips volumes another quadlet or container still references (with the role's own `.container` files still present, it would skip them all).

**Host-network apps** (`plex`) open firewalld themselves. `server_setup` owns the default zone and prunes anything it doesn't list, except services prefixed `homelab-`. The app runs `include_role` of `jaredhocutt.homelab.server_setup` with `tasks_from: firewalld_service` and `server_setup_firewalld_service_name` / `_includes` (predefined services) / `_ports`, which writes `/etc/firewalld/services/homelab-<name>.xml` and allows it. `destroy.yml` uses `tasks_from: firewalld_service_remove`. Both are no-ops when firewalld isn't running.

**Podman API access.** No role mounts the host's Podman socket by default. Give an app the API with a `socket_proxy` instance, deployed the way `newt` is: the playbook imports `jaredhocutt.homelab.socket_proxy` after the app with `socket_proxy_name: socket-proxy-<role>`, `socket_proxy_attach_to: <container>` and `socket_proxy_allow: "{{ socket_proxy_<role>_allow }}"` (HTTP method to path regex, only the calls the app makes), tagged `[socket_proxy, <role>]`. Like newt, the proxy (wollomatic/socket-proxy, read-only, no capabilities) joins the app's network namespace and `Requires=` the app, and listens on `127.0.0.1:2375` there, so only that app reaches it; the app's file points the app at `tcp://127.0.0.1:2375` (`traefik_docker_endpoint`; for glance, `sock-path` in its `glance.yml`). A host that wants the unfiltered socket instead adds the mount to `<role>_container_volumes`. traefik and glance are proxied this way on every host. A new role whose app uses the API follows them: no socket mount in its defaults, the endpoint as a variable defaulting to upstream's socket path (like `traefik_docker_endpoint`) or set in the app's config, and a `socket_proxy` instance in the playbook, with `tcp://127.0.0.1:2375` and `socket_proxy_<role>_allow` in the role's host_vars file. That only works for an app that starts without the API, since the proxy can't start until the app is running. An app that exits when the API is unreachable (`dozzle`) uses `socket_proxy_network_mode: bridge` instead: the proxy joins the app's network, starts and stops with it (`Before=`, `PartOf=` and `WantedBy=` the app), and accepts only the app's hostname (`SP_ALLOWFROM`), and the app connects to `tcp://socket-proxy-<role>:2375`.

**Dependency capabilities.** If a role needs something only its `podman` dependency provides (e.g. `socket_proxy`, `traefik` and `glance` set `podman_enable_socket: true` so the API socket exists), set it as `vars:` on that dependency entry in the role's `meta/main.yml`. A role's `defaults/main.yml` does not override a dependency's defaults for the dependency's own tasks, and inventory shouldn't carry it.

### Authentication / SSO

The goal is SSO through Authentik on as many apps as possible on `apps` (and Pangolin on `edge`). For `pta`, the plan is Authelia instead, which isn't deployed yet.
- **Prefer native OIDC.** Put the issuer/well-known URL and other non-secret settings in `<role>_container_env`. Route the client ID and secret through `<role>_secrets` / `<role>_container_secrets`, from BWS secrets named `<role>_oidc_client_id` / `_secret` or similar. The provider is shown to users as "Hocutt SSO". Good examples are `homebox`, `karakeep` and `tandoor`; tandoor's JSON provider config goes in a Podman secret, not plain env.
- **Otherwise use forward-auth.** Set `<role>_traefik_auth: true`, and list the paths that must skip the browser login (API, webhooks, mobile apps) in `<role>_traefik_noauth_paths`.
- Many apps are configured for SSO in their own UI, so the repo alone doesn't show full SSO coverage.

When adding a new role, follow this pattern. The `/new-role <app>` command (`.claude/commands/new-role.md`) covers the whole workflow: it researches the app, picks the closest existing role, scaffolds from it with `uv run task duplicate-role <existing_role> <new_role>`, and wires up the inventory, playbook and molecule scenario.

### Inventory and host groups

- `inventory/hosts.yml` defines the hosts `apps`, `pta`, `edge`, `router` and `localhost`, with `ansible_host` resolved through `bws` lookups (`edge` has none; its IP is set at runtime). Playbooks target hosts by name. The only groups are `linux` (`apps`, `pta`, `edge`) and `network` (`router`).
- `inventory/group_vars/all/{all.yml,vault.yml}` holds the shared variables, and `group_vars/linux.yml` the Linux-host ones. The vault file is encrypted.
- `inventory/host_vars/{apps,edge,pta,router}/` are directories that Ansible merges into each host's variables, with one file per role named after the role (and its playbook tag), e.g. `apps/karakeep.yml`. A role's `newt_<role>_*` and `socket_proxy_<role>_*` variables live in the role's file, while each of those roles' image tag lives in its own file (`newt.yml`, `socket_proxy.yml`) and applies to every instance on the host. Host-wide variables go in `common.yml` (`common_traefik_domain`, shared volumes, `ansible_python_interpreter`), `server_setup.yml` and `kickstart.yml`; edge's droplet and firewall provisioning variables are in `digitalocean.yml`, and its DNS variables in `cloudflare.yml`. A new role gets its own file, and a variable must be defined in only one file per host. The router's files are named after the pfSense area they configure (`dns.yml` for the DNS resolver, `haproxy.yml` for HAProxy backends), with `ansible_python_interpreter` in `common.yml`; both are plain text, with the domain and every IP as a `bws` lookup (`pfsense_dns_entry_*`, `pfsense_haproxy_<backend>_address`). `localhost.yml` is still a single file.
- `edge` is special: `playbooks/edge.yml` runs `connection: local` to provision a DigitalOcean droplet (droplet + reserved IP + firewalls + Cloudflare wildcard DNS), then `add_host`s the resulting IP and continues against it.

### Image tag updates

- Every `<service>_image_tag:` line in inventory ends with the exact `skopeo list-tags … | jq …` pipeline that lists its candidate tags; keep it intact whenever you touch the line. Versions that aren't image tags (e.g. `backrest_version`) use `# github-release <owner>/<repo>` instead.
- To hold a tag back, append `# hold: <reason>` (freeze it) or `# hold: <compose-file url>` (follow upstream's exact pin, for sidecars such as karakeep's meilisearch) to the same line. Only the `# hold:` form counts.
- The `scripts/check_image_tags.py` docstring is the reference for markers, URL placeholders, `--drift` and the pull check; `/update-image-tags` is the update workflow.

## Working in this repo

- **Never commit.** Every commit is GPG-signed and signed off, which Claude can't do. Stage changes if that helps, then give a ready-to-run command in a bash block using the user's alias `git cmt` (`commit -sS`), e.g. `git cmt -m "Add and install <role>"`. Commit messages must never mention Claude or AI: no `Co-Authored-By` trailer and no "Generated with" line. For unattended work only, commit to one topic branch per item off `main` with `git commit --no-gpg-sign`; the user reviews it with `git diff main...<branch>` and re-signs before merging. Never commit on `main`.
- **Ask with clickable options.** When a decision is needed, use AskUserQuestion with options rather than asking the user to type a keyword.
- **Diffs are reviewed in VS Code / GitLens.** Don't send rendered HTML diffs.
