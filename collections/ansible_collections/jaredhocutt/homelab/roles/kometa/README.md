# kometa

Deploys [Kometa](https://kometa.wiki) as a Podman Quadlet container. It has no web UI and runs on the schedule in `KOMETA_TIMES`.

## Config as code

Set `kometa_config` to the contents of Kometa's `config.yml`, as data. The role writes it to `/config/config.yml` in the config volume, with a "Managed by Ansible" header, and restarts Kometa when it changes. Set `KOMETA_READ_ONLY_CONFIG: "true"` in `kometa_container_env` so Kometa never rewrites the file.

`kometa_config_files` holds any other files under `/config` (collection, metadata, overlay or playlist files), keyed by path relative to `/config`, e.g. `collections/movies.yml`. A dict value is written as YAML; a string value is written as is. Reference them from `kometa_config` as `config/<path>`.

Leave `kometa_config` empty (the default) and the role doesn't touch the config. Files the role stops managing stay in the volume, and `assets/`, `logs/` and `config.cache` are never touched.

## Secrets

Don't put secrets in `kometa_config`. Kometa replaces `<<name>>` in any `config.yml` value with the environment variable `KOMETA_<NAME>`, so pass the value as a Podman secret:

```yaml
kometa_secrets:
  kometa_plex_token: "{{ lookup('jaredhocutt.homelab.bws', 'kometa_plex_token') }}"
kometa_container_secrets:
  - kometa_plex_token,type=env,target=KOMETA_PLEXTOKEN
kometa_config:
  plex:
    token: <<plextoken>>
```

The secret must be `type=env`: Podman's default type mounts it as a file, which Kometa never reads. Kometa only fills in placeholders in `config.yml`, not in `kometa_config_files`, and leaves values under `template_variables` alone (there, `<<...>>` are template variables).
