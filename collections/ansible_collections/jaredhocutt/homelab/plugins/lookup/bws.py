#!/usr/bin/env python3

from __future__ import absolute_import, division, print_function

__metaclass__ = type

DOCUMENTATION = """
name: bws
author:
  - Jared Hocutt (@jaredhocutt)
short_description: Lookup secrets from Bitwarden Secrets Manager by name
description:
  - This lookup resolves a Bitwarden secret by its name (key) instead of UUID.
  - The first lookup of a playbook run logs in once, lists every secret the
    machine account can see and fetches all of their values in a single
    request. Every later lookup in the run is answered from that result, so a
    run makes three API requests in total no matter how many lookups it does.
  - Ansible runs each task in a forked worker process, so an in-memory cache
    alone would be lost after every task. The result is therefore also kept in
    a cache file inside Ansible's per-run local temp directory
    (C(DEFAULT_LOCAL_TMP), C(~/.ansible/tmp/ansible-local-*)), which Ansible
    deletes when the run exits. The file is encrypted with a key derived from
    the access token and is readable only by the current user.
  - A secret changed in Bitwarden during a run is not seen until the next run.
options:
  _terms:
    description: Secret name (key) to lookup.
    required: true
  organization_id:
    description: Bitwarden organization UUID.
    default: $BWS_ORGANIZATION_ID
    required: true
    type: string
    env:
      - name: BWS_ORGANIZATION_ID
  access_token:
    description: Access token to use.
    default: $BWS_ACCESS_TOKEN
    env:
      - name: BWS_ACCESS_TOKEN
    required: true
    type: string
  base_url:
    description: Base URL for the Bitwarden instance.
    default: https://vault.bitwarden.com
    required: false
    type: string
  api_url:
    description: API URL. If provided, identity_url must also be provided.
    default: https://api.bitwarden.com
    required: false
    type: string
  identity_url:
    description: Identity URL. If provided, api_url must also be provided.
    default: https://identity.bitwarden.com
    required: false
    type: string
  state_file_dir:
    description: Directory to store state file for authentication.
    default: ~/.config/bitwarden-sm-ansible
    required: false
    type: string
  field:
    description: Field to return from the secret.
    default: value
    required: false
    type: string
    choices:
      - id
      - organizationId
      - projectId
      - key
      - value
      - note
      - creationDate
      - revisionDate
  cache:
    description:
      - Share the fetched secrets between all processes of the playbook run
        through the encrypted per-run cache file.
      - When false, each worker process fetches the secrets itself (once per
        process), which is the old behavior and makes far more API requests.
    default: true
    required: false
    type: bool
    env:
      - name: BWS_LOOKUP_CACHE
"""

EXAMPLES = """
- name: Lookup a secret by name
  ansible.builtin.debug:
    msg: "{{ lookup('jaredhocutt.homelab.bws', 'my-secret-name') }}"

- name: Lookup a secret with explicit organization ID
  ansible.builtin.debug:
    msg: "{{ lookup('jaredhocutt.homelab.bws', 'my-secret-name', organization_id='<org-uuid>') }}"

- name: Lookup a field other than the value
  ansible.builtin.debug:
    msg: "{{ lookup('jaredhocutt.homelab.bws', 'my-secret-name', field='note') }}"
"""

RETURN = """
_list:
  description: The requested field of each secret.
  type: list
  elements: str
"""

import base64
import fcntl
import hashlib
import json
import os
import tempfile

from ansible import constants as C
from ansible.errors import AnsibleError, AnsibleLookupError
from ansible.plugins.lookup import LookupBase
from ansible.utils.display import Display

display = Display()

try:
    from bitwarden_sdk import BitwardenClient, DeviceType, client_settings_from_dict
except ImportError as e:
    raise AnsibleError(
        "The jaredhocutt.homelab.bws lookup plugin requires the 'bitwarden-sdk' "
        "python package."
    ) from e

try:
    from cryptography.fernet import Fernet, InvalidToken
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
except ImportError as e:
    raise AnsibleError(
        "The jaredhocutt.homelab.bws lookup plugin requires the 'cryptography' "
        "python package."
    ) from e


BITWARDEN_BASE_URL = "https://vault.bitwarden.com"
CACHE_FORMAT_VERSION = 1
CACHE_KEY_INFO = b"jaredhocutt.homelab.bws run cache v1"


class LookupModule(LookupBase):
    # Process-level cache: cache_id -> {secret name: secret dict}
    _secrets_cache = {}

    def run(self, terms, variables=None, **kwargs):
        self.set_options(var_options=variables, direct=kwargs)

        if not terms:
            raise AnsibleError("No secret name provided")

        organization_id = self.get_option("organization_id") or os.getenv("BWS_ORGANIZATION_ID")
        if not organization_id:
            raise AnsibleError(
                "organization_id is required. Set BWS_ORGANIZATION_ID or pass "
                "organization_id as a keyword argument."
            )

        access_token = self.get_option("access_token") or os.getenv("BWS_ACCESS_TOKEN")
        if not access_token:
            raise AnsibleError(
                "access_token is required. Set BWS_ACCESS_TOKEN or pass "
                "access_token as a keyword argument."
            )

        field = self.get_option("field") or "value"
        secrets = self._get_secrets(access_token, organization_id)

        results = []
        for secret_name in terms:
            if secret_name not in secrets:
                raise AnsibleLookupError(
                    f"No secret found with name '{secret_name}'. "
                    f"Ensure the secret exists and the machine account has access to it."
                )
            secret = secrets[secret_name]
            display.vv(f"bws: resolved '{secret_name}' -> {secret['id']}")
            results.append(secret.get(field))

        return results

    # ------------------------------------------------------------------
    # Caching
    # ------------------------------------------------------------------

    def _get_secrets(self, access_token, organization_id):
        api_url, identity_url = self._get_urls()
        cache_id = hashlib.sha256(
            "\0".join((access_token, organization_id, api_url)).encode()
        ).hexdigest()

        cached = LookupModule._secrets_cache.get(cache_id)
        if cached is not None:
            display.vvv("bws: using in-process secrets cache")
            return cached

        run_dir = self._get_run_dir()
        if run_dir is None:
            secrets = self._fetch_secrets(access_token, organization_id, api_url, identity_url)
        else:
            cache_file = os.path.join(run_dir, f"bws-{cache_id[:16]}.cache")
            fernet = Fernet(self._derive_key(access_token, organization_id))

            # Hold an exclusive lock while checking and filling the cache, so
            # parallel forks that miss at the same time wait for one fetch
            # instead of all hitting the API.
            with open(cache_file + ".lock", "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    secrets = self._read_cache(cache_file, fernet)
                    if secrets is None:
                        secrets = self._fetch_secrets(
                            access_token, organization_id, api_url, identity_url
                        )
                        self._write_cache(cache_file, fernet, secrets)
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)

        LookupModule._secrets_cache[cache_id] = secrets
        return secrets

    def _get_run_dir(self):
        if not self.get_option("cache"):
            display.vv("bws: run cache disabled, caching in this process only")
            return None

        # Created once by the main ansible process at startup and inherited by
        # every forked worker; removed by Ansible when the run exits.
        run_dir = getattr(C, "DEFAULT_LOCAL_TMP", None)
        if not run_dir or not os.path.isdir(run_dir):
            display.vv("bws: no per-run local temp dir, caching in this process only")
            return None
        return run_dir

    @staticmethod
    def _derive_key(access_token, organization_id):
        key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=organization_id.encode(),
            info=CACHE_KEY_INFO,
        ).derive(access_token.encode())
        return base64.urlsafe_b64encode(key)

    @staticmethod
    def _read_cache(cache_file, fernet):
        try:
            with open(cache_file, "rb") as f:
                payload = json.loads(fernet.decrypt(f.read()))
        except FileNotFoundError:
            return None
        except (InvalidToken, ValueError) as e:
            display.vv(f"bws: ignoring unreadable run cache ({type(e).__name__})")
            return None

        if payload.get("version") != CACHE_FORMAT_VERSION:
            return None

        display.vv(f"bws: loaded {len(payload['secrets'])} secret(s) from run cache")
        return payload["secrets"]

    @staticmethod
    def _write_cache(cache_file, fernet, secrets):
        data = fernet.encrypt(
            json.dumps({"version": CACHE_FORMAT_VERSION, "secrets": secrets}).encode()
        )
        # mkstemp creates the file with mode 0600; replace it atomically so a
        # reader never sees a partial file.
        fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(cache_file), prefix=".bws-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp_path, cache_file)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass
            raise

    # ------------------------------------------------------------------
    # Bitwarden API
    # ------------------------------------------------------------------

    def _get_urls(self):
        base_url = (self.get_option("base_url") or BITWARDEN_BASE_URL).rstrip("/")
        api_url = self.get_option("api_url")
        identity_url = self.get_option("identity_url")

        # Derive API/Identity URLs from base_url if it's not the default
        if base_url != BITWARDEN_BASE_URL:
            api_url = f"{base_url}/api"
            identity_url = f"{base_url}/identity"

        return api_url, identity_url

    def _fetch_secrets(self, access_token, organization_id, api_url, identity_url):
        display.vv("bws: fetching secrets from Bitwarden Secrets Manager")

        client = BitwardenClient(
            client_settings_from_dict(
                {
                    "apiUrl": api_url,
                    "deviceType": DeviceType.SDK,
                    "identityUrl": identity_url,
                    "userAgent": "bitwarden/sm-ansible",
                }
            )
        )

        # Authenticate
        state_file_dir = os.path.expanduser(self.get_option("state_file_dir"))
        os.makedirs(state_file_dir, exist_ok=True)

        # Extract access_token_id for state file naming (matches upstream pattern)
        try:
            first_part = access_token.split(":")[0]
            access_token_id = first_part.split(".")[1]
        except (IndexError, ValueError):
            access_token_id = "default"

        state_file = os.path.join(state_file_dir, access_token_id)

        try:
            try:
                client.auth().login_access_token(access_token, state_file)
            except AttributeError:
                client.access_token_login(access_token, state_file)
        except Exception as e:
            raise AnsibleError(f"Failed to login with access token: {e}") from e

        # List all secrets (names and IDs only)
        try:
            response = client.secrets().list(organization_id)
        except Exception as e:
            raise AnsibleError(
                f"Failed to list secrets for organization '{organization_id}': {e}"
            ) from e

        if not response.data or not response.data.data:
            raise AnsibleError(
                f"No secrets returned for organization '{organization_id}'. "
                f"Ensure the machine account has access."
                + (f" Error: {response.error_message}" if response.error_message else "")
            )

        name_to_id = {}
        for identifier in response.data.data:
            name = identifier.key
            secret_id = str(identifier.id)
            if name in name_to_id:
                display.warning(
                    f"bws: duplicate secret name '{name}' found "
                    f"(UUIDs: {name_to_id[name]}, {secret_id}). Using first occurrence."
                )
                continue
            name_to_id[name] = secret_id

        # Fetch every value in one request
        try:
            response = client.secrets().get_by_ids(list(name_to_id.values()))
        except Exception as e:
            raise AnsibleError(
                f"Failed to fetch secrets for organization '{organization_id}': {e}"
            ) from e

        if not response.data or response.data.data is None:
            raise AnsibleError(
                f"Failed to fetch secrets for organization '{organization_id}'."
                + (f" Error: {response.error_message}" if response.error_message else "")
            )

        by_id = {}
        for secret in response.data.data:
            secret_dict = secret.to_dict()
            by_id[secret_dict["id"]] = secret_dict

        secrets = {}
        for name, secret_id in name_to_id.items():
            if secret_id not in by_id:
                display.warning(f"bws: no value returned for secret '{name}' ({secret_id})")
                continue
            secrets[name] = by_id[secret_id]

        display.vv(f"bws: fetched {len(secrets)} secret(s)")
        return secrets
