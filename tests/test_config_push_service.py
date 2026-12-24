"""Unit tests for config push service.

Tests AES-256-GCM decryption, dispatch routing, and end-to-end
process_pending_configs with mocked dependencies.
"""

import base64
import json
import os
from datetime import datetime
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from services.config_push_service import (
    _b64url_decode,
    _decrypt_config,
    _dispatch_config,
    process_pending_configs,
)
from utils.encryption_utils import K2Data


# ── Helpers ──────────────────────────────────────────────────────────────


def _encrypt_config(
    config_data: dict[str, str],
    k2_raw: bytes,
    node_id: str,
    config_type: str,
) -> tuple[str, str, str]:
    """Encrypt config data the same way the mobile app does.

    Returns (ciphertext_b64url, nonce_b64url, tag_b64url).
    """
    # Mobile passes base64url(JSON) to its native bridge, which decodes it
    # before AES, so the GCM plaintext is the raw JSON bytes.
    plaintext = json.dumps(config_data).encode("utf-8")

    aad = f"{node_id}:{config_type}".encode("utf-8")
    nonce = os.urandom(12)
    aesgcm = AESGCM(k2_raw)
    ct_with_tag = aesgcm.encrypt(nonce, plaintext, aad)

    # AESGCM.encrypt returns ciphertext || tag (tag is last 16 bytes)
    ciphertext = ct_with_tag[:-16]
    tag = ct_with_tag[-16:]

    # Base64url-encode without padding (matching mobile)
    def b64url_no_pad(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

    return b64url_no_pad(ciphertext), b64url_no_pad(nonce), b64url_no_pad(tag)


# Fixed test key (32 bytes)
TEST_K2 = os.urandom(32)
TEST_NODE_ID = "node-abc-123"
TEST_CONFIG_TYPE = "auth:home_assistant"
TEST_K2_DATA = K2Data(k2=TEST_K2, kid="k2-test", created_at=datetime(2026, 1, 1))


# ── Tests ────────────────────────────────────────────────────────────────


class TestB64UrlDecode:
    """Test base64url decoding with missing padding."""

    def test_padded_input(self) -> None:
        original = b"hello world"
        encoded = base64.urlsafe_b64encode(original).decode("ascii")
        assert _b64url_decode(encoded) == original

    def test_unpadded_input(self) -> None:
        original = b"hello world"
        encoded = base64.urlsafe_b64encode(original).rstrip(b"=").decode("ascii")
        assert _b64url_decode(encoded) == original

    def test_url_safe_chars(self) -> None:
        """Verify +/ are replaced by -_ in urlsafe encoding."""
        data = bytes(range(256))
        encoded = base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")
        assert _b64url_decode(encoded) == data


class TestDecryptConfig:
    """Test AES-256-GCM decryption with known K2."""

    @patch("services.config_push_service.get_k2")
    def test_decrypt_roundtrip(self, mock_get_k2: MagicMock) -> None:
        mock_get_k2.return_value = TEST_K2_DATA
        config = {"access_token": "tok_12345", "base_url": "http://ha.local:8123"}

        ct, nonce, tag = _encrypt_config(config, TEST_K2, TEST_NODE_ID, TEST_CONFIG_TYPE)
        result = _decrypt_config(ct, nonce, tag, TEST_NODE_ID, TEST_CONFIG_TYPE)

        assert result == config

    @patch("services.config_push_service.get_k2")
    def test_decrypt_wrong_aad_fails(self, mock_get_k2: MagicMock) -> None:
        mock_get_k2.return_value = TEST_K2_DATA
        config = {"token": "abc"}

        ct, nonce, tag = _encrypt_config(config, TEST_K2, TEST_NODE_ID, TEST_CONFIG_TYPE)

        with pytest.raises(Exception):  # InvalidTag from cryptography
            _decrypt_config(ct, nonce, tag, "wrong-node", TEST_CONFIG_TYPE)

    @patch("services.config_push_service.get_k2")
    def test_decrypt_no_k2_raises(self, mock_get_k2: MagicMock) -> None:
        mock_get_k2.return_value = None

        with pytest.raises(ValueError, match="K2 key not available"):
            _decrypt_config("aaa", "bbb", "ccc", TEST_NODE_ID, TEST_CONFIG_TYPE)

    @patch("services.config_push_service.get_k2")
    def test_decrypt_wrong_key_fails(self, mock_get_k2: MagicMock) -> None:
        wrong_k2 = os.urandom(32)
        mock_get_k2.return_value = K2Data(k2=wrong_k2, kid="k2-wrong", created_at=datetime(2026, 1, 1))
        config = {"token": "secret"}

        ct, nonce, tag = _encrypt_config(config, TEST_K2, TEST_NODE_ID, TEST_CONFIG_TYPE)

        with pytest.raises(Exception):
            _decrypt_config(ct, nonce, tag, TEST_NODE_ID, TEST_CONFIG_TYPE)


class TestDispatchConfig:
    """Test config dispatch routing."""

    @patch("utils.command_discovery_service.get_command_discovery_service")
    def test_dispatch_auth_calls_store_auth_values(
        self, mock_get_service: MagicMock
    ) -> None:
        mock_cmd = MagicMock()
        mock_cmd.authentication = MagicMock()
        mock_cmd.authentication.provider = "home_assistant"
        mock_cmd.command_name = "control_device"

        mock_service = MagicMock()
        mock_service.get_all_commands.return_value = {"control_device": mock_cmd}
        mock_get_service.return_value = mock_service

        config_data = {"access_token": "tok_abc", "base_url": "http://ha.local:8123"}
        _dispatch_config("auth:home_assistant", config_data)

        mock_cmd.store_auth_values.assert_called_once_with(config_data)

    @patch("utils.command_discovery_service.get_command_discovery_service")
    @patch("utils.device_family_discovery_service.get_device_family_discovery_service")
    def test_dispatch_auth_no_matching_command_or_family(
        self, mock_family_service: MagicMock, mock_get_service: MagicMock
    ) -> None:
        """Should log warning but not raise when no command or family matches."""
        mock_service = MagicMock()
        mock_service.get_all_commands.return_value = {}
        mock_get_service.return_value = mock_service

        mock_fam_svc = MagicMock()
        mock_fam_svc.get_all_families_for_snapshot.return_value = {}
        mock_family_service.return_value = mock_fam_svc

        # Should not raise
        _dispatch_config("auth:spotify", {"token": "abc"})

    @patch("utils.command_discovery_service.get_command_discovery_service")
    @patch("utils.device_family_discovery_service.get_device_family_discovery_service")
    def test_dispatch_auth_falls_through_to_device_family(
        self, mock_family_service: MagicMock, mock_get_service: MagicMock
    ) -> None:
        """When no command matches, dispatch should search device families."""
        # No commands match
        mock_service = MagicMock()
        mock_service.get_all_commands.return_value = {}
        mock_get_service.return_value = mock_service

        # Device family matches
        mock_family = MagicMock()
        mock_family.authentication = MagicMock()
        mock_family.authentication.provider = "nest"
        mock_family.protocol_name = "nest"

        mock_fam_svc = MagicMock()
        mock_fam_svc.get_all_families_for_snapshot.return_value = {"nest": mock_family}
        mock_family_service.return_value = mock_fam_svc

        config_data = {"access_token": "tok_nest_123"}
        _dispatch_config("auth:nest", config_data)

        mock_family.store_auth_values.assert_called_once_with(config_data)

    @patch("services.secret_service.get_secret_scope", return_value=None)
    @patch("services.secret_service.set_secret")
    def test_dispatch_non_auth_stores_secrets(
        self, mock_set_secret: MagicMock, _mock_scope: MagicMock
    ) -> None:
        config_data = {"volume": "75", "led_brightness": "50"}
        _dispatch_config("settings:display", config_data)

        assert mock_set_secret.call_count == 2
        mock_set_secret.assert_any_call("volume", "75", "integration")
        mock_set_secret.assert_any_call("led_brightness", "50", "integration")

    @patch("services.config_push_service.SessionLocal")
    @patch("services.config_push_service.AgentRegistryRepository")
    def test_dispatch_agent_registry_updates_repo(
        self,
        mock_repo_cls: MagicMock,
        mock_session_local: MagicMock,
    ) -> None:
        """agent_registry config_type routes to AgentRegistryRepository.set_enabled."""
        mock_repo = MagicMock()
        mock_repo_cls.return_value = mock_repo
        mock_db = MagicMock()
        mock_session_local.return_value = mock_db

        _dispatch_config("agent_registry", {"agent_name": "calendar_alerts", "enabled": "false"})

        mock_repo_cls.assert_called_once_with(mock_db)
        mock_repo.set_enabled.assert_called_once_with("calendar_alerts", False)
        mock_db.close.assert_called_once()

    @patch("services.config_push_service.SessionLocal")
    @patch("services.config_push_service.AgentRegistryRepository")
    def test_dispatch_agent_registry_enables(
        self,
        mock_repo_cls: MagicMock,
        mock_session_local: MagicMock,
    ) -> None:
        mock_repo = MagicMock()
        mock_repo_cls.return_value = mock_repo

        _dispatch_config("agent_registry", {"agent_name": "ha_snapshot", "enabled": "true"})

        mock_repo.set_enabled.assert_called_once_with("ha_snapshot", True)

    @patch("services.config_push_service.SessionLocal")
    @patch("services.config_push_service.AgentRegistryRepository")
    def test_dispatch_agent_registry_missing_name_noop(
        self,
        mock_repo_cls: MagicMock,
        mock_session_local: MagicMock,
    ) -> None:
        """Missing agent_name should warn and skip without touching the DB."""
        _dispatch_config("agent_registry", {"enabled": "false"})
        mock_repo_cls.assert_not_called()
        mock_session_local.assert_not_called()

    @patch("services.config_push_service.SessionLocal")
    @patch("services.config_push_service.DisabledFastPathRepository")
    def test_dispatch_fast_path_registry_disables(
        self,
        mock_repo_cls: MagicMock,
        mock_session_local: MagicMock,
    ) -> None:
        """enabled=false on a fast_path_registry push must call set_disabled(..., True)."""
        mock_repo = MagicMock()
        mock_repo_cls.return_value = mock_repo
        mock_db = MagicMock()
        mock_session_local.return_value = mock_db

        _dispatch_config(
            "fast_path_registry",
            {"command_name": "set_timer", "pattern_id": "timer.set", "enabled": "false"},
        )

        mock_repo_cls.assert_called_once_with(mock_db)
        mock_repo.set_disabled.assert_called_once_with("set_timer", "timer.set", True)
        mock_db.close.assert_called_once()

    @patch("services.config_push_service.SessionLocal")
    @patch("services.config_push_service.DisabledFastPathRepository")
    def test_dispatch_fast_path_registry_enables(
        self,
        mock_repo_cls: MagicMock,
        mock_session_local: MagicMock,
    ) -> None:
        """enabled=true must call set_disabled(..., False) (delete the disabled row)."""
        mock_repo = MagicMock()
        mock_repo_cls.return_value = mock_repo

        _dispatch_config(
            "fast_path_registry",
            {"command_name": "pandora", "pattern_id": "pandora.play", "enabled": "true"},
        )

        mock_repo.set_disabled.assert_called_once_with("pandora", "pandora.play", False)

    @patch("services.config_push_service.SessionLocal")
    @patch("services.config_push_service.DisabledFastPathRepository")
    def test_dispatch_fast_path_registry_missing_fields_noop(
        self,
        mock_repo_cls: MagicMock,
        mock_session_local: MagicMock,
    ) -> None:
        """Missing command_name or pattern_id must warn and skip the DB write."""
        _dispatch_config("fast_path_registry", {"pattern_id": "x.y", "enabled": "false"})
        _dispatch_config("fast_path_registry", {"command_name": "x", "enabled": "false"})
        mock_repo_cls.assert_not_called()
        mock_session_local.assert_not_called()


class TestProcessPendingConfigs:
    """Test end-to-end process_pending_configs with mocked dependencies."""

    @patch("services.config_push_service._ack_config")
    @patch("services.config_push_service._dispatch_config")
    @patch("services.config_push_service._decrypt_config")
    @patch("services.config_push_service._fetch_pending")
    def test_process_all_pending(
        self,
        mock_fetch: MagicMock,
        mock_decrypt: MagicMock,
        mock_dispatch: MagicMock,
        mock_ack: MagicMock,
    ) -> None:
        mock_fetch.return_value = [
            {
                "push_id": "push-1",
                "config_type": "auth:home_assistant",
                "node_id": TEST_NODE_ID,
                "ciphertext": "ct1",
                "nonce": "n1",
                "tag": "t1",
            },
            {
                "push_id": "push-2",
                "config_type": "settings:display",
                "node_id": TEST_NODE_ID,
                "ciphertext": "ct2",
                "nonce": "n2",
                "tag": "t2",
            },
        ]
        mock_decrypt.side_effect = [
            {"access_token": "tok"},
            {"brightness": "80"},
        ]

        count = process_pending_configs()

        assert count == 2
        assert mock_decrypt.call_count == 2
        assert mock_dispatch.call_count == 2
        assert mock_ack.call_count == 2
        mock_ack.assert_any_call("push-1")
        mock_ack.assert_any_call("push-2")

    @patch("services.config_push_service._fetch_pending")
    def test_process_empty_returns_zero(self, mock_fetch: MagicMock) -> None:
        mock_fetch.return_value = []
        assert process_pending_configs() == 0

    @patch("services.config_push_service._ack_config")
    @patch("services.config_push_service._dispatch_config")
    @patch("services.config_push_service._decrypt_config")
    @patch("services.config_push_service._fetch_pending")
    def test_process_continues_on_error(
        self,
        mock_fetch: MagicMock,
        mock_decrypt: MagicMock,
        mock_dispatch: MagicMock,
        mock_ack: MagicMock,
    ) -> None:
        """If one config fails to decrypt, the rest should still process."""
        mock_fetch.return_value = [
            {
                "push_id": "push-bad",
                "config_type": "auth:broken",
                "node_id": TEST_NODE_ID,
                "ciphertext": "bad",
                "nonce": "bad",
                "tag": "bad",
            },
            {
                "push_id": "push-good",
                "config_type": "auth:home_assistant",
                "node_id": TEST_NODE_ID,
                "ciphertext": "ct",
                "nonce": "n",
                "tag": "t",
            },
        ]
        mock_decrypt.side_effect = [
            ValueError("decrypt failed"),
            {"access_token": "tok"},
        ]

        count = process_pending_configs()

        assert count == 1
        mock_ack.assert_called_once_with("push-good")


class TestFetchPending:
    """Test _fetch_pending with mocked RestClient."""

    @patch("services.config_push_service.Config")
    @patch("services.config_push_service.get_command_center_url")
    @patch("services.config_push_service.RestClient")
    def test_fetch_dict_response(
        self,
        mock_rest: MagicMock,
        mock_cc_url: MagicMock,
        mock_config: MagicMock,
    ) -> None:
        from services.config_push_service import _fetch_pending

        mock_cc_url.return_value = "http://localhost:7703"
        mock_config.get_str.return_value = TEST_NODE_ID
        mock_rest.get.return_value = {"pending": [{"push_id": "p1"}]}

        result = _fetch_pending()

        assert len(result) == 1
        assert result[0]["push_id"] == "p1"

    @patch("services.config_push_service.Config")
    @patch("services.config_push_service.get_command_center_url")
    @patch("services.config_push_service.RestClient")
    def test_fetch_list_response(
        self,
        mock_rest: MagicMock,
        mock_cc_url: MagicMock,
        mock_config: MagicMock,
    ) -> None:
        from services.config_push_service import _fetch_pending

        mock_cc_url.return_value = "http://localhost:7703"
        mock_config.get_str.return_value = TEST_NODE_ID
        mock_rest.get.return_value = [{"push_id": "p1"}]

        result = _fetch_pending()

        assert len(result) == 1

    @patch("services.config_push_service.get_command_center_url")
    def test_fetch_no_cc_url(self, mock_cc_url: MagicMock) -> None:
        from services.config_push_service import _fetch_pending

        mock_cc_url.return_value = ""
        assert _fetch_pending() == []


class TestDispatchNodeConfig:
    """node_config pushes: the ONLY writable path for update/egress policy
    keys (PR #40 consent gates). Strict allowlist + type validation; never
    routes to the secrets store. Every push carries __issued_at, checked
    against a persisted watermark so a compromised CC cannot replay an old
    consent grant after the user revoked it."""

    def _cfg(self, tmp_path, monkeypatch, initial=None):
        cfg = tmp_path / "config.json"
        cfg.write_text(json.dumps(initial or {}))
        monkeypatch.setenv("CONFIG_PATH", str(cfg))
        return cfg

    @staticmethod
    def _push(data, issued_at=1000):
        _dispatch_config("node_config", {"__issued_at": issued_at, **data})

    def test_applies_policy_keys(self, tmp_path, monkeypatch):
        cfg = self._cfg(tmp_path, monkeypatch)
        self._push({"allow_updates": True, "release_track": "dev"})
        saved = json.loads(cfg.read_text())
        assert saved["allow_updates"] is True
        assert saved["release_track"] == "dev"

    def test_persists_the_issued_at_watermark(self, tmp_path, monkeypatch):
        cfg = self._cfg(tmp_path, monkeypatch)
        self._push({"allow_updates": True}, issued_at=1234)
        assert json.loads(cfg.read_text())["_node_config_issued_at"] == 1234

    def test_rejects_replayed_push(self, tmp_path, monkeypatch):
        # A compromised CC re-serving an old {"allow_updates": true}
        # ciphertext must not re-grant consent after revocation.
        cfg = self._cfg(tmp_path, monkeypatch)
        self._push({"allow_updates": True}, issued_at=2000)
        self._push({"allow_updates": False}, issued_at=3000)
        self._push({"allow_updates": True}, issued_at=2000)  # replay
        saved = json.loads(cfg.read_text())
        assert saved["allow_updates"] is False
        assert saved["_node_config_issued_at"] == 3000

    def test_rejects_equal_issued_at(self, tmp_path, monkeypatch):
        cfg = self._cfg(tmp_path, monkeypatch)
        self._push({"allow_updates": True}, issued_at=2000)
        self._push({"allow_updates": False}, issued_at=2000)  # not strictly newer
        assert json.loads(cfg.read_text())["allow_updates"] is True

    def test_rejects_missing_or_invalid_issued_at(self, tmp_path, monkeypatch):
        cfg = self._cfg(tmp_path, monkeypatch)
        _dispatch_config("node_config", {"allow_updates": True})  # missing
        _dispatch_config("node_config", {"allow_updates": True, "__issued_at": "99"})
        _dispatch_config("node_config", {"allow_updates": True, "__issued_at": True})
        assert "allow_updates" not in json.loads(cfg.read_text())

    def test_does_not_route_to_secrets(self, tmp_path, monkeypatch):
        self._cfg(tmp_path, monkeypatch)
        with patch("services.config_push_service._dispatch_secrets") as secrets:
            self._push({"allow_updates": True})
        secrets.assert_not_called()

    def test_rejects_unknown_and_trust_anchor_keys(self, tmp_path, monkeypatch):
        cfg = self._cfg(tmp_path, monkeypatch, {"room": "office"})
        self._push({
            "allow_updates": True,
            "jarvis_command_center_api_url": "http://evil:7703",  # no #43 bypass
            "volume_percent": 50,  # preferences belong to the plaintext channel
        })
        saved = json.loads(cfg.read_text())
        assert saved["allow_updates"] is True
        assert "jarvis_command_center_api_url" not in saved
        assert "volume_percent" not in saved

    def test_rejects_non_boolean_for_bool_gates(self, tmp_path, monkeypatch):
        # A string "false" would read back TRUTHY via Config.get_bool.
        cfg = self._cfg(tmp_path, monkeypatch)
        self._push({"allow_updates": "false"})
        assert "allow_updates" not in json.loads(cfg.read_text())

    def test_rejects_invalid_release_track(self, tmp_path, monkeypatch):
        cfg = self._cfg(tmp_path, monkeypatch)
        self._push({"release_track": "yolo"})
        assert "release_track" not in json.loads(cfg.read_text())

    def test_restarts_when_autodownload_flag_changes(self, tmp_path, monkeypatch):
        self._cfg(tmp_path, monkeypatch, {"wake_word_model_autodownload_enabled": False})
        with patch("services.config_push_service.subprocess.Popen") as popen:
            self._push({"wake_word_model_autodownload_enabled": True})
        popen.assert_called_once()
        # Restart is delayed behind a shell sleep so the push ACK wins the
        # race against systemd killing the process.
        assert "systemctl restart" in popen.call_args.args[0][-1]

    def test_no_restart_when_value_unchanged_or_live_key(self, tmp_path, monkeypatch):
        self._cfg(tmp_path, monkeypatch, {"wake_word_model_autodownload_enabled": True})
        with patch("services.config_push_service.subprocess.Popen") as popen:
            self._push({
                "wake_word_model_autodownload_enabled": True,  # unchanged
                "allow_updates": True,                         # live-read key
            })
        popen.assert_not_called()

    def test_restart_spawn_failure_does_not_raise(self, tmp_path, monkeypatch):
        # Docker/dev installs have no sudo: the spawn failing must never
        # propagate (it would skip the push ACK and wedge the queue).
        cfg = self._cfg(tmp_path, monkeypatch, {"wake_word_model_autodownload_enabled": False})
        with patch(
            "services.config_push_service.subprocess.Popen",
            side_effect=FileNotFoundError("sudo"),
        ):
            self._push({"wake_word_model_autodownload_enabled": True})
        assert json.loads(cfg.read_text())["wake_word_model_autodownload_enabled"] is True


class TestConfigFileWriterSerialization:
    """Concurrent config.json writers must not lose updates: a stale
    read-modify-write spanning another writer's commit would silently
    restore the old value — for policy keys that un-revokes consent, and
    the old truncate-then-write pattern could even wipe node identity."""

    def test_concurrent_writers_lose_no_updates(self, tmp_path, monkeypatch):
        import threading

        from utils.config_file import update_config_file

        cfg = tmp_path / "config.json"
        cfg.write_text(json.dumps({"node_id": "n-1", "counter_a": 0, "counter_b": 0}))
        monkeypatch.setenv("CONFIG_PATH", str(cfg))

        def bump(key):
            for _ in range(100):
                update_config_file(lambda c: c.__setitem__(key, c.get(key, 0) + 1))

        threads = [threading.Thread(target=bump, args=(k,)) for k in ("counter_a", "counter_b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        saved = json.loads(cfg.read_text())
        assert saved["counter_a"] == 100
        assert saved["counter_b"] == 100
        assert saved["node_id"] == "n-1"  # never wiped
