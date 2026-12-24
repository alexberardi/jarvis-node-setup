"""Config push handler — polls CC, decrypts with K2, dispatches, ACKs.

Mobile pushes encrypted config to CC, CC stores it and notifies via MQTT.
This service handles the node side: poll → decrypt → dispatch → ACK.
"""

import base64
import json
import subprocess
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from jarvis_log_client import JarvisLogger

from clients.rest_client import RestClient
from constants.config_policy import (
    POLICY_KEYS_REQUIRING_RESTART,
    UPDATE_POLICY_KEYS,
    VALID_RELEASE_TRACKS,
)
from db import SessionLocal
from repositories.agent_registry_repository import AgentRegistryRepository
from repositories.command_registry_repository import CommandRegistryRepository
from repositories.disabled_fast_path_repository import DisabledFastPathRepository
from utils.config_file import update_config_file
from utils.config_service import Config
from utils.encryption_utils import get_k2
from utils.service_discovery import get_command_center_url

logger = JarvisLogger(service="jarvis-node")


def process_pending_configs() -> int:
    """Poll CC for pending configs, decrypt, dispatch, ACK.

    Returns:
        Number of configs successfully processed.
    """
    pending = _fetch_pending()
    if not pending:
        return 0

    processed: int = 0
    # Node knows its own ID; CC pending endpoint doesn't return it
    node_id: str = Config.get_str("node_id", "") or ""

    for item in pending:
        # CC returns "id", not "push_id"
        push_id: str = item.get("id", "") or item.get("push_id", "")
        config_type: str = item.get("config_type", "")

        try:
            config_data = _decrypt_config(
                ciphertext_b64=item.get("ciphertext", ""),
                nonce_b64=item.get("nonce", ""),
                tag_b64=item.get("tag", ""),
                node_id=node_id,
                config_type=config_type,
            )
            _dispatch_config(config_type, config_data)
            _ack_config(push_id)
            processed += 1
            logger.info(
                "Config push processed",
                push_id=push_id[:8],
                config_type=config_type,
            )
        except Exception as e:
            logger.error(
                "Failed to process config push",
                push_id=push_id[:8],
                config_type=config_type,
                error=str(e),
            )

    return processed


def _fetch_pending() -> list[dict[str, Any]]:
    """GET /api/v0/nodes/{node_id}/config/pending via RestClient."""
    base_url: str = get_command_center_url() or ""
    if not base_url:
        logger.error("Cannot fetch pending configs: command center URL not resolved")
        return []

    node_id: str = Config.get_str("node_id", "") or ""
    if not node_id:
        logger.error("Cannot fetch pending configs: node_id not configured")
        return []

    url = f"{base_url.rstrip('/')}/api/v0/nodes/{node_id}/config/pending"
    result = RestClient.get(url, timeout=15)

    if result is None:
        return []

    # CC returns {"pending": [...]} or a list directly
    if isinstance(result, dict):
        return result.get("pending", [])
    if isinstance(result, list):
        return result
    return []


def _decrypt_config(
    ciphertext_b64: str,
    nonce_b64: str,
    tag_b64: str,
    node_id: str,
    config_type: str,
) -> dict[str, str]:
    """AES-256-GCM decrypt with K2.

    Mobile hands base64url(JSON.stringify(configData)) to its native crypto
    module, which base64url-decodes it before AES-256-GCM, so after GCM
    decrypt we get raw JSON bytes, which we parse.

    Args:
        ciphertext_b64: Base64url-encoded ciphertext (may lack padding).
        nonce_b64: Base64url-encoded 12-byte nonce (may lack padding).
        tag_b64: Base64url-encoded 16-byte GCM tag (may lack padding).
        node_id: Node ID for AAD.
        config_type: Config type for AAD (e.g., "auth:home_assistant").

    Returns:
        Decrypted config data as dict.

    Raises:
        ValueError: If K2 is not available or decryption fails.
    """
    k2_data = get_k2()
    if k2_data is None:
        raise ValueError("K2 key not available — node may not be provisioned")

    ciphertext = _b64url_decode(ciphertext_b64)
    nonce = _b64url_decode(nonce_b64)
    tag = _b64url_decode(tag_b64)

    # AES-GCM: ciphertext || tag is the standard input for AESGCM.decrypt
    aad = f"{node_id}:{config_type}".encode("utf-8")
    aesgcm = AESGCM(k2_data.k2)

    plaintext_bytes = aesgcm.decrypt(nonce, ciphertext + tag, aad)

    # Native crypto module base64url-decodes inputs before encrypting,
    # so decrypted plaintext is raw JSON bytes
    return json.loads(plaintext_bytes)


def _dispatch_config(config_type: str, config_data: dict[str, str]) -> None:
    """Route decrypted config to the appropriate handler.

    - auth:* types → find command with matching authentication.provider,
      call store_auth_values().
    - command_registry → update enabled/disabled state for a command.
    - Other types → store each key-value pair as a secret.
    """
    if config_type.startswith("auth:"):
        provider = config_type[len("auth:"):]  # e.g., "home_assistant"
        _dispatch_auth(provider, config_data)
    elif config_type == "command_registry":
        _dispatch_command_registry(config_data)
    elif config_type == "agent_registry":
        _dispatch_agent_registry(config_data)
    elif config_type == "fast_path_registry":
        _dispatch_fast_path_registry(config_data)
    elif config_type == "node_config":
        _dispatch_node_config(config_data)
    else:
        _dispatch_secrets(config_data)


def _dispatch_node_config(config_data: dict[str, Any]) -> None:
    """Apply update/egress policy keys to config.json.

    This is the ONLY writable path for the PR #40 consent gates
    (``allow_updates``, ``wake_word_model_autodownload_enabled``,
    ``release_track``): it is end-to-end K2-encrypted, so command-center
    cannot forge a write — unlike the plaintext ``update_node_config``
    MQTT channel, which rejects these keys. Strict allowlist: anything
    outside UPDATE_POLICY_KEYS is rejected here (preferences belong to
    the plaintext channel; secrets to the secrets store).

    Replay guard: CC stores every pushed ciphertext, so without freshness
    a compromised CC could re-serve an old ``{"allow_updates": true}``
    push after the user revoked consent. The mobile app embeds a
    ``__issued_at`` timestamp INSIDE the encrypted payload; we persist a
    monotonic watermark and reject anything not strictly newer. The
    comparison happens under the config-file lock so two pushes can't
    both pass the check.

    Type validation matters: ``Config.get_bool`` reads any non-empty
    string not in its false-set as True, so a string ``"false"`` must
    never be persisted for a boolean gate.
    """
    issued_at = config_data.pop("__issued_at", None)
    if isinstance(issued_at, bool) or not isinstance(issued_at, (int, float)):
        logger.warning(
            "node_config push rejected: missing or invalid __issued_at (replay guard)"
        )
        return

    applied: dict[str, Any] = {}
    rejected: list[str] = []
    for key, value in config_data.items():
        if key not in UPDATE_POLICY_KEYS:
            rejected.append(key)
        elif key == "release_track":
            if isinstance(value, str) and value in VALID_RELEASE_TRACKS:
                applied[key] = value
            else:
                rejected.append(key)
        elif isinstance(value, bool):
            applied[key] = value
        else:
            rejected.append(key)

    if rejected:
        logger.warning("node_config push: rejected keys", rejected=rejected)
    if not applied:
        return

    outcome: dict[str, Any] = {}

    def _mutate(config: dict[str, Any]) -> None:
        watermark = config.get("_node_config_issued_at", 0)
        if isinstance(watermark, bool) or not isinstance(watermark, (int, float)):
            watermark = 0
        if issued_at <= watermark:
            outcome["replayed"] = watermark
            return
        outcome["changed_restart_keys"] = {
            key for key in (set(applied) & POLICY_KEYS_REQUIRING_RESTART)
            if config.get(key) != applied[key]
        }
        config.update(applied)
        config["_node_config_issued_at"] = issued_at

    try:
        update_config_file(_mutate)
    except OSError as e:
        logger.error("node_config push: config write failed", error=str(e))
        return

    if "replayed" in outcome:
        logger.warning(
            "node_config push rejected: stale __issued_at (replay guard)",
            issued_at=issued_at,
            watermark=outcome["replayed"],
        )
        return

    logger.info("Node policy config updated via K2 push", keys=sorted(applied))

    if outcome.get("changed_restart_keys"):
        # These keys are only consulted at service startup (e.g. the wake
        # model is only downloaded at voice-listener init) — restart so the
        # toggle visibly takes effect instead of silently waiting for the
        # next reboot. The sleep gives process_pending_configs time to ACK
        # the push before systemd kills us; spawn failures (no sudo on
        # docker/dev installs) must never skip that ACK.
        logger.info(
            "Restarting service to apply policy keys",
            keys=sorted(outcome["changed_restart_keys"]),
        )
        try:
            subprocess.Popen(
                ["sh", "-c", "sleep 3; exec sudo systemctl restart jarvis-node"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as e:
            logger.warning(
                "Policy restart spawn failed — change applies at next restart",
                error=str(e),
            )


def _dispatch_command_registry(config_data: dict[str, str]) -> None:
    """Update command enabled/disabled state in the registry."""
    command_name = config_data.get("command_name", "")
    enabled_str = config_data.get("enabled", "true")
    enabled = enabled_str.lower() in ("true", "1", "yes")

    if not command_name:
        logger.warning("command_registry push missing command_name")
        return

    db = SessionLocal()
    try:
        repo = CommandRegistryRepository(db)
        repo.set_enabled(command_name, enabled)
    finally:
        db.close()

    logger.info("Command registry updated", command=command_name, enabled=enabled)

    # Refresh discovery cache so the change takes effect immediately
    from utils.command_discovery_service import get_command_discovery_service
    get_command_discovery_service().refresh_now()


def _dispatch_agent_registry(config_data: dict[str, str]) -> None:
    """Update agent enabled/disabled state in the registry.

    The scheduler reads the enabled-map on every tick (cached for a short TTL),
    so after writing we invalidate that cache — the next scheduled check then
    picks up the new state immediately instead of waiting out the TTL.
    """
    agent_name = config_data.get("agent_name", "")
    enabled_str = config_data.get("enabled", "true")
    enabled = enabled_str.lower() in ("true", "1", "yes")

    if not agent_name:
        logger.warning("agent_registry push missing agent_name")
        return

    db = SessionLocal()
    try:
        repo = AgentRegistryRepository(db)
        repo.set_enabled(agent_name, enabled)
    finally:
        db.close()

    # Force the scheduler to re-read on its next tick (it caches the
    # enabled-map to avoid a SQLCipher session every 10s).
    try:
        from services.agent_scheduler_service import get_agent_scheduler_service

        get_agent_scheduler_service().invalidate_enabled_cache()
    except Exception as e:
        logger.warning("Could not invalidate scheduler enabled-cache", error=str(e))

    logger.info("Agent registry updated", agent=agent_name, enabled=enabled)


def _dispatch_fast_path_registry(config_data: dict[str, str]) -> None:
    """Update a single fast-path pattern's enabled/disabled state.

    Payload shape: {"command_name": "set_timer", "pattern_id": "timer.set",
                    "enabled": "true" | "false"}

    Enabled=true removes the pattern from the disabled-list table (sparse
    storage — enabled is the default). Enabled=false inserts a row. The
    next call to try_pre_route() picks up the new state via the single-pass
    repository read at the top of that method, so no cache refresh needed.
    """
    command_name = config_data.get("command_name", "")
    pattern_id = config_data.get("pattern_id", "")
    enabled_str = config_data.get("enabled", "true")
    enabled = enabled_str.lower() in ("true", "1", "yes")

    if not command_name or not pattern_id:
        logger.warning(
            "fast_path_registry push missing command_name or pattern_id",
            command_name=command_name,
            pattern_id=pattern_id,
        )
        return

    db = SessionLocal()
    try:
        repo = DisabledFastPathRepository(db)
        # set_disabled flips it the right way: enabled=True deletes any row,
        # enabled=False inserts one (idempotent both ways).
        repo.set_disabled(command_name, pattern_id, not enabled)
    finally:
        db.close()

    logger.info(
        "Fast-path registry updated",
        command_name=command_name,
        pattern_id=pattern_id,
        enabled=enabled,
    )


def _dispatch_auth(provider: str, config_data: dict[str, str]) -> None:
    """Find command matching auth provider and call store_auth_values()."""
    from utils.command_discovery_service import get_command_discovery_service

    service = get_command_discovery_service()
    commands = service.get_all_commands()

    # Find first command that declares this provider
    for cmd in commands.values():
        if cmd.authentication and cmd.authentication.provider == provider:
            logger.info(
                "Dispatching auth config to command",
                provider=provider,
                command=cmd.command_name,
            )
            cmd.store_auth_values(config_data)
            _clear_reauth_flag(provider)
            return

    # No command matched — check device families
    from utils.device_family_discovery_service import get_device_family_discovery_service

    family_service = get_device_family_discovery_service()
    families = family_service.get_all_families_for_snapshot()

    for family in families.values():
        if family.authentication and family.authentication.provider == provider:
            logger.info(
                "Dispatching auth config to device family",
                provider=provider,
                family=family.protocol_name,
            )
            family.store_auth_values(config_data)
            _clear_reauth_flag(provider)
            return

    logger.warning("No command or device family found for auth provider", provider=provider)


def _clear_reauth_flag(provider: str) -> None:
    """Fresh credentials arrived: the provider no longer needs re-auth."""
    from services.command_auth_service import clear_auth_flag_quietly

    clear_auth_flag_quietly(provider)


def _dispatch_secrets(config_data: dict[str, str]) -> None:
    """Store non-auth config values as secrets.

    If __user_id__ is present, secrets are stored with scope='user' and the
    given user_id. Otherwise, scope is looked up from existing DB rows
    (pre-seeded by install_command), falling back to 'integration'.
    """
    from services.secret_service import get_secret_scope, set_secret

    user_id_str = config_data.pop("__user_id__", None)
    user_id: int | None = int(user_id_str) if user_id_str else None

    for key, value in config_data.items():
        if user_id is not None:
            # Mobile sent a user_id — this is a personal secret
            set_secret(key, str(value), "user", user_id=user_id)
            logger.debug("Stored user secret", key=key, user_id=user_id)
        else:
            scope: str = get_secret_scope(key) or "integration"
            set_secret(key, str(value), scope)
            logger.debug("Stored config secret", key=key, scope=scope)


def _ack_config(push_id: str) -> None:
    """POST /api/v0/nodes/{node_id}/config/{push_id}/ack."""
    base_url: str = get_command_center_url() or ""
    if not base_url:
        logger.error("Cannot ACK config push: command center URL not resolved")
        return

    node_id: str = Config.get_str("node_id", "") or ""
    if not node_id:
        logger.error("Cannot ACK config push: node_id not configured")
        return

    url = f"{base_url.rstrip('/')}/api/v0/nodes/{node_id}/config/{push_id}/ack"
    result = RestClient.post(url, data={}, timeout=10)

    if result is None:
        logger.warning("Config push ACK failed", push_id=push_id[:8])


def _b64url_decode(data: str) -> bytes:
    """Decode base64url with missing padding tolerance."""
    padding_needed = (4 - len(data) % 4) % 4
    return base64.urlsafe_b64decode(data + "=" * padding_needed)
