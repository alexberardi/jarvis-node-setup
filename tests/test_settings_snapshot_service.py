"""Tests for settings_snapshot_service."""

import json
import os
from unittest.mock import MagicMock, patch

import pytest

from services.settings_snapshot_service import (
    build_snapshot,
    encrypt_snapshot,
    handle_snapshot_request,
    upload_snapshot,
)


def _make_mock_secret(key: str, scope: str, description: str, value_type: str, required: bool) -> MagicMock:
    """Create a mock IJarvisSecret."""
    secret = MagicMock()
    secret.key = key
    secret.scope = scope
    secret.description = description
    secret.value_type = value_type
    secret.required = required
    return secret


def _make_mock_parameter(
    name: str,
    param_type: str = "str",
    description: str | None = None,
    required: bool = False,
    default_value: str | None = None,
    enum_values: list[str] | None = None,
) -> MagicMock:
    """Create a mock IJarvisParameter."""
    param = MagicMock()
    param.name = name
    param.param_type = param_type
    param.description = description
    param.required = required
    param.default_value = default_value
    param.enum_values = enum_values
    param.to_dict.return_value = {
        "name": name,
        "type": param_type,
        "description": description,
        "required": required,
        "default_value": default_value,
        "enum_values": enum_values,
    }
    return param


def _make_mock_command(
    name: str,
    description: str,
    secrets: list[MagicMock],
    parameters: list[MagicMock] | None = None,
) -> MagicMock:
    """Create a mock IJarvisCommand."""
    cmd = MagicMock()
    cmd.command_name = name
    cmd.description = description
    cmd.required_secrets = secrets
    cmd.parameters = parameters or []
    cmd.associated_service = None
    cmd.authentication = None
    return cmd


def _make_mock_button(text: str, action: str, btype: str, icon: str | None = None) -> MagicMock:
    """Create a mock IJarvisButton."""
    btn = MagicMock()
    btn.button_text = text
    btn.button_action = action
    btn.button_type = btype
    btn.button_icon = icon
    d: dict[str, str] = {"button_text": text, "button_action": action, "button_type": btype}
    if icon:
        d["button_icon"] = icon
    btn.to_dict.return_value = d
    return btn


def _make_mock_family(
    protocol_name: str,
    friendly_name: str,
    description: str,
    connection_type: str = "lan",
    supported_domains: list[str] | None = None,
    secrets: list[MagicMock] | None = None,
    authentication: MagicMock | None = None,
    missing_secrets: list[str] | None = None,
    supported_actions: list[MagicMock] | None = None,
) -> MagicMock:
    """Create a mock IJarvisDeviceProtocol for snapshot tests."""
    family = MagicMock()
    family.protocol_name = protocol_name
    family.friendly_name = friendly_name
    family.description = description
    family.connection_type = connection_type
    family.supported_domains = supported_domains or []
    family.required_secrets = secrets or []
    family.authentication = authentication
    family.validate_secrets.return_value = missing_secrets or []
    if supported_actions is not None:
        family.supported_actions = supported_actions
    else:
        family.supported_actions = [
            _make_mock_button("Turn On", "turn_on", "primary", "power"),
            _make_mock_button("Turn Off", "turn_off", "secondary", "power-off"),
        ]
    return family


class TestBuildSnapshot:
    """Tests for build_snapshot()."""

    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_builds_snapshot_with_set_and_unset_secrets(
        self, mock_discovery, mock_get_secret, mock_family_discovery
    ):
        mock_family_service = MagicMock()
        mock_family_service.get_all_families_for_snapshot.return_value = {}
        mock_family_discovery.return_value = mock_family_service

        api_key_secret = _make_mock_secret(
            "API_KEY", "integration", "API key", "string", True
        )
        location_secret = _make_mock_secret(
            "LOCATION", "integration", "Location", "string", False
        )
        cmd = _make_mock_command("get_weather", "Weather", [api_key_secret, location_secret])

        mock_service = MagicMock()
        mock_service.get_all_commands.return_value = {"get_weather": cmd}
        mock_discovery.return_value = mock_service

        mock_get_secret.side_effect = lambda key, scope: "abc123" if key == "API_KEY" else None

        snapshot = build_snapshot()

        assert snapshot["schema_version"] == 1
        assert snapshot["commands_schema_version"] == 2
        assert len(snapshot["commands"]) == 1

        weather = snapshot["commands"][0]
        assert weather["command_name"] == "get_weather"
        assert weather["description"] == "Weather"
        assert len(weather["secrets"]) == 2

        api_entry = weather["secrets"][0]
        assert api_entry["key"] == "API_KEY"
        assert api_entry["is_set"] is True
        assert "value" not in api_entry  # never include actual values

        loc_entry = weather["secrets"][1]
        assert loc_entry["key"] == "LOCATION"
        assert loc_entry["is_set"] is False

    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_includes_commands_without_secrets(self, mock_discovery, mock_get_secret, mock_family_discovery):
        mock_family_service = MagicMock()
        mock_family_service.get_all_families_for_snapshot.return_value = {}
        mock_family_discovery.return_value = mock_family_service

        cmd_no_secrets = _make_mock_command("jokes", "Tell a joke", [])
        cmd_with_secrets = _make_mock_command(
            "weather",
            "Weather",
            [_make_mock_secret("KEY", "integration", "Key", "string", True)],
        )

        mock_service = MagicMock()
        mock_service.get_all_commands.return_value = {
            "jokes": cmd_no_secrets,
            "weather": cmd_with_secrets,
        }
        mock_discovery.return_value = mock_service
        mock_get_secret.return_value = None

        snapshot = build_snapshot()
        assert len(snapshot["commands"]) == 2
        names = [c["command_name"] for c in snapshot["commands"]]
        assert "jokes" in names
        assert "weather" in names
        jokes = next(c for c in snapshot["commands"] if c["command_name"] == "jokes")
        assert jokes["secrets"] == []

    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_includes_parameters_in_snapshot(self, mock_discovery, mock_get_secret, mock_family_discovery):
        """Commands with parameters include them in the snapshot."""
        mock_family_service = MagicMock()
        mock_family_service.get_all_families_for_snapshot.return_value = {}
        mock_family_discovery.return_value = mock_family_service
        location_param = _make_mock_parameter(
            "location", param_type="str", description="City name", required=True,
        )
        unit_param = _make_mock_parameter(
            "units", param_type="str", description="Temperature units",
            required=False, default_value="fahrenheit",
            enum_values=["fahrenheit", "celsius"],
        )
        secret = _make_mock_secret("API_KEY", "integration", "API key", "string", True)
        cmd = _make_mock_command(
            "get_weather", "Weather", [secret], parameters=[location_param, unit_param],
        )

        mock_service = MagicMock()
        mock_service.get_all_commands.return_value = {"get_weather": cmd}
        mock_discovery.return_value = mock_service
        mock_get_secret.return_value = "key123"

        snapshot = build_snapshot()
        weather = snapshot["commands"][0]
        assert "parameters" in weather
        assert len(weather["parameters"]) == 2

        loc = weather["parameters"][0]
        assert loc["name"] == "location"
        assert loc["type"] == "str"
        assert loc["required"] is True

        units = weather["parameters"][1]
        assert units["name"] == "units"
        assert units["enum_values"] == ["fahrenheit", "celsius"]
        assert units["default_value"] == "fahrenheit"

    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_omits_parameters_when_empty(self, mock_discovery, mock_get_secret, mock_family_discovery):
        """Commands with no parameters should not include a parameters key."""
        mock_family_service = MagicMock()
        mock_family_service.get_all_families_for_snapshot.return_value = {}
        mock_family_discovery.return_value = mock_family_service
        secret = _make_mock_secret("KEY", "integration", "Key", "string", True)
        cmd = _make_mock_command("simple", "Simple cmd", [secret])

        mock_service = MagicMock()
        mock_service.get_all_commands.return_value = {"simple": cmd}
        mock_discovery.return_value = mock_service
        mock_get_secret.return_value = None

        snapshot = build_snapshot()
        assert "parameters" not in snapshot["commands"][0]

    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_empty_commands_returns_empty_list(self, mock_discovery, mock_get_secret, mock_family_discovery):
        mock_family_service = MagicMock()
        mock_family_service.get_all_families_for_snapshot.return_value = {}
        mock_family_discovery.return_value = mock_family_service

        mock_service = MagicMock()
        mock_service.get_all_commands.return_value = {}
        mock_discovery.return_value = mock_service

        snapshot = build_snapshot()
        assert snapshot["commands"] == []

    @patch("services.settings_snapshot_service.DisabledFastPathRepository")
    @patch("services.settings_snapshot_service.SessionLocal")
    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_includes_fast_paths_when_command_declares_patterns(
        self, mock_discovery, mock_get_secret, mock_family_discovery,
        mock_session_local, mock_disabled_repo_cls,
    ):
        from jarvis_command_sdk import FastPathPattern

        mock_family_service = MagicMock()
        mock_family_service.get_all_families_for_snapshot.return_value = {}
        mock_family_discovery.return_value = mock_family_service

        cmd = _make_mock_command("set_timer", "Set a timer", secrets=[])
        cmd.fast_path_patterns = [
            FastPathPattern(
                id="timer.set",
                description="Set a timer from 'timer' phrases",
                example="set a 5 minute timer",
            ),
            FastPathPattern(
                id="timer.wake_me",
                description="Wake-me variant",
                example="wake me in 20 minutes",
            ),
        ]

        mock_service = MagicMock()
        mock_service.get_all_commands.return_value = {"set_timer": cmd}
        mock_discovery.return_value = mock_service
        mock_get_secret.return_value = None

        # Disabled list: timer.wake_me is opted out, timer.set is still on.
        mock_repo = MagicMock()
        mock_repo.get_all_disabled.return_value = {"set_timer": {"timer.wake_me"}}
        mock_disabled_repo_cls.return_value = mock_repo

        snapshot = build_snapshot()
        entry = snapshot["commands"][0]
        assert "fast_paths" in entry
        assert len(entry["fast_paths"]) == 2

        by_id = {fp["id"]: fp for fp in entry["fast_paths"]}
        assert by_id["timer.set"]["enabled"] is True
        assert by_id["timer.set"]["description"].startswith("Set a timer")
        assert by_id["timer.wake_me"]["enabled"] is False

    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_omits_fast_paths_when_command_declares_none(
        self, mock_discovery, mock_get_secret, mock_family_discovery,
    ):
        mock_family_service = MagicMock()
        mock_family_service.get_all_families_for_snapshot.return_value = {}
        mock_family_discovery.return_value = mock_family_service

        cmd = _make_mock_command("plain", "Plain command", secrets=[])
        cmd.fast_path_patterns = []

        mock_service = MagicMock()
        mock_service.get_all_commands.return_value = {"plain": cmd}
        mock_discovery.return_value = mock_service
        mock_get_secret.return_value = None

        snapshot = build_snapshot()
        assert "fast_paths" not in snapshot["commands"][0]


class TestSnapshotResilience:
    """Third-party components (Pantry packages) can raise from any property
    access. The snapshot must isolate failures so one bad component doesn't
    drop the whole snapshot, and it must surface a `_errors` field so the
    mobile UI can render a configuration-error badge.
    """

    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_broken_required_secrets_emits_entry_with_errors_field(
        self, mock_discovery, mock_get_secret, mock_family_discovery
    ):
        mock_family_service = MagicMock()
        mock_family_service.get_all_families_for_snapshot.return_value = {}
        mock_family_discovery.return_value = mock_family_service

        broken = MagicMock()
        broken.command_name = "broken_cmd"
        broken.description = "Broken"
        type(broken).required_secrets = property(
            lambda self: (_ for _ in ()).throw(ValueError("scope must be integration"))
        )
        broken.parameters = []
        broken.associated_service = None
        broken.authentication = None

        mock_service = MagicMock()
        mock_service.get_all_commands.return_value = {"broken_cmd": broken}
        mock_discovery.return_value = mock_service
        mock_get_secret.return_value = None

        snapshot = build_snapshot()

        assert len(snapshot["commands"]) == 1
        entry = snapshot["commands"][0]
        assert entry["command_name"] == "broken_cmd"
        assert entry["secrets"] == []
        assert "_errors" in entry
        assert "required_secrets" in entry["_errors"]

    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_one_bad_command_does_not_drop_other_commands(
        self, mock_discovery, mock_get_secret, mock_family_discovery
    ):
        mock_family_service = MagicMock()
        mock_family_service.get_all_families_for_snapshot.return_value = {}
        mock_family_discovery.return_value = mock_family_service

        good_secret = _make_mock_secret("OK_KEY", "integration", "ok", "string", True)
        good = _make_mock_command("good_cmd", "Good", [good_secret])

        broken = MagicMock()
        broken.command_name = "broken_cmd"
        broken.description = "Broken"
        type(broken).required_secrets = property(
            lambda self: (_ for _ in ()).throw(ValueError("boom"))
        )
        broken.parameters = []
        broken.associated_service = None
        broken.authentication = None

        mock_service = MagicMock()
        mock_service.get_all_commands.return_value = {
            "good_cmd": good,
            "broken_cmd": broken,
        }
        mock_discovery.return_value = mock_service
        mock_get_secret.side_effect = lambda key, scope, user_id=None: (
            "value" if key == "OK_KEY" else None
        )

        snapshot = build_snapshot()

        names = {c["command_name"] for c in snapshot["commands"]}
        assert names == {"good_cmd", "broken_cmd"}
        good_entry = next(c for c in snapshot["commands"] if c["command_name"] == "good_cmd")
        broken_entry = next(c for c in snapshot["commands"] if c["command_name"] == "broken_cmd")
        assert "_errors" not in good_entry
        assert len(good_entry["secrets"]) == 1
        assert "_errors" in broken_entry

    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_broken_parameters_does_not_lose_secrets(
        self, mock_discovery, mock_get_secret, mock_family_discovery
    ):
        mock_family_service = MagicMock()
        mock_family_service.get_all_families_for_snapshot.return_value = {}
        mock_family_discovery.return_value = mock_family_service

        secret = _make_mock_secret("KEY", "integration", "k", "string", True)
        cmd = MagicMock()
        cmd.command_name = "partial_cmd"
        cmd.description = "Partial"
        cmd.required_secrets = [secret]
        type(cmd).parameters = property(
            lambda self: (_ for _ in ()).throw(RuntimeError("parameter explosion"))
        )
        cmd.associated_service = None
        cmd.authentication = None

        mock_service = MagicMock()
        mock_service.get_all_commands.return_value = {"partial_cmd": cmd}
        mock_discovery.return_value = mock_service
        mock_get_secret.side_effect = lambda key, scope, user_id=None: "hello"

        snapshot = build_snapshot()

        entry = snapshot["commands"][0]
        assert len(entry["secrets"]) == 1
        assert "_errors" in entry
        assert "parameters" in entry["_errors"]


def _make_mock_agent(
    name: str,
    description: str,
    interval_seconds: int = 300,
    run_on_startup: bool = True,
) -> MagicMock:
    """Create a mock IJarvisAgent for snapshot tests."""
    agent = MagicMock()
    agent.name = name
    agent.description = description
    agent.schedule.interval_seconds = interval_seconds
    agent.schedule.run_on_startup = run_on_startup
    return agent


class TestAgentsInSnapshot:
    """Tests for the agents key in build_snapshot()."""

    @patch("services.settings_snapshot_service._build_agent_to_service_map")
    @patch("services.settings_snapshot_service.AgentRegistryRepository")
    @patch("services.settings_snapshot_service.SessionLocal")
    @patch("services.settings_snapshot_service.get_agent_discovery_service")
    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_snapshot_includes_agents(
        self,
        mock_cmd_discovery,
        mock_get_secret,
        mock_family_discovery,
        mock_agent_discovery,
        mock_session_local,
        mock_repo_cls,
        mock_service_map,
    ):
        mock_cmd_service = MagicMock()
        mock_cmd_service.get_all_commands.return_value = {}
        mock_cmd_discovery.return_value = mock_cmd_service

        mock_family_service = MagicMock()
        mock_family_service.get_all_families_for_snapshot.return_value = {}
        mock_family_discovery.return_value = mock_family_service

        cal = _make_mock_agent("calendar_alerts", "Calendar reminders", interval_seconds=300)
        ha = _make_mock_agent("ha_snapshot", "Home Assistant state", interval_seconds=60)
        agent_service = MagicMock()
        agent_service.get_all_agents.return_value = {"calendar_alerts": cal, "ha_snapshot": ha}
        mock_agent_discovery.return_value = agent_service

        mock_repo = MagicMock()
        mock_repo.get_all.return_value = {"ha_snapshot": False}  # one disabled
        mock_repo_cls.return_value = mock_repo

        mock_service_map.return_value = {"ha_snapshot": "Home Assistant"}

        snapshot = build_snapshot()

        assert "agents" in snapshot
        agents_by_name = {a["agent_name"]: a for a in snapshot["agents"]}
        assert set(agents_by_name) == {"calendar_alerts", "ha_snapshot"}

        cal_entry = agents_by_name["calendar_alerts"]
        assert cal_entry["description"] == "Calendar reminders"
        assert cal_entry["enabled"] is True  # not in registry → default enabled
        assert cal_entry["schedule"] == {"interval_seconds": 300, "run_on_startup": True}
        assert "associated_service" not in cal_entry  # no parent package

        ha_entry = agents_by_name["ha_snapshot"]
        assert ha_entry["enabled"] is False
        assert ha_entry["associated_service"] == "Home Assistant"

    @patch("services.settings_snapshot_service.get_agent_discovery_service")
    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_snapshot_agents_key_always_present(
        self,
        mock_cmd_discovery,
        mock_get_secret,
        mock_family_discovery,
        mock_agent_discovery,
    ):
        """Even when no agents are discovered, the agents key must exist (as empty list)."""
        mock_cmd_service = MagicMock()
        mock_cmd_service.get_all_commands.return_value = {}
        mock_cmd_discovery.return_value = mock_cmd_service

        mock_family_service = MagicMock()
        mock_family_service.get_all_families_for_snapshot.return_value = {}
        mock_family_discovery.return_value = mock_family_service

        agent_service = MagicMock()
        agent_service.get_all_agents.return_value = {}
        mock_agent_discovery.return_value = agent_service

        snapshot = build_snapshot()
        assert snapshot["agents"] == []


class TestPackageHealthInSnapshot:
    """Phase 3 of resilient installs: unconfigured agents are LISTED with a
    needs-setup marker (instead of silently hidden), and failed module
    imports from both discovery services become synthetic entries that reuse
    the `_errors` badge plumbing ("Failed to load" on mobile).
    """

    def _agent_mocks(
        self,
        mock_agent_discovery,
        mock_repo_cls,
        mock_service_map,
        *,
        agents=None,
        unconfigured=None,
        failed=None,
        registry=None,
        service_map=None,
    ):
        agent_service = MagicMock()
        agent_service.get_all_agents.return_value = agents or {}
        agent_service.get_unconfigured_agents.return_value = unconfigured or {}
        agent_service.get_failed_modules.return_value = failed or {}
        mock_agent_discovery.return_value = agent_service

        mock_repo = MagicMock()
        mock_repo.get_all.return_value = registry or {}
        mock_repo_cls.return_value = mock_repo

        mock_service_map.return_value = service_map or {}

    @patch("services.settings_snapshot_service._build_agent_to_service_map")
    @patch("services.settings_snapshot_service.AgentRegistryRepository")
    @patch("services.settings_snapshot_service.SessionLocal")
    @patch("services.settings_snapshot_service.get_agent_discovery_service")
    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_unconfigured_agents_listed_with_fixable_secrets(
        self,
        mock_cmd_discovery,
        mock_get_secret,
        mock_family_discovery,
        mock_agent_discovery,
        mock_session_local,
        mock_repo_cls,
        mock_service_map,
    ):
        mock_cmd_service = MagicMock()
        mock_cmd_service.get_all_commands.return_value = {}
        mock_cmd_service.get_failed_modules.return_value = {}
        mock_cmd_discovery.return_value = mock_cmd_service

        mock_family_service = MagicMock()
        mock_family_service.get_all_families_for_snapshot.return_value = {}
        mock_family_discovery.return_value = mock_family_service

        secret = _make_mock_secret(
            "EMAIL_PASSWORD", "integration", "Email password", "string", True
        )
        agent = _make_mock_agent("email_alerts", "Email alert checks", interval_seconds=300)
        agent.required_secrets = [secret]
        self._agent_mocks(
            mock_agent_discovery, mock_repo_cls, mock_service_map,
            unconfigured={"email_alerts": (agent, ["EMAIL_PASSWORD"])},
            service_map={"email_alerts": "Email"},
        )
        mock_get_secret.return_value = None

        snapshot = build_snapshot()

        agents_by_name = {a["agent_name"]: a for a in snapshot["agents"]}
        assert "email_alerts" in agents_by_name
        entry = agents_by_name["email_alerts"]
        assert entry["unconfigured"] is True
        assert entry["missing_secrets"] == ["EMAIL_PASSWORD"]
        assert entry["enabled"] is True  # registry default, not forced off
        assert entry["description"] == "Email alert checks"
        assert entry["schedule"] == {"interval_seconds": 300, "run_on_startup": True}
        assert entry["associated_service"] == "Email"
        # The secrets list is built normally so the user can FIX the agent
        # from the card — that's the whole point of listing it.
        assert len(entry["secrets"]) == 1
        assert entry["secrets"][0]["key"] == "EMAIL_PASSWORD"
        assert entry["secrets"][0]["is_set"] is False
        assert "_errors" not in entry

    @patch("services.settings_snapshot_service._build_agent_to_service_map")
    @patch("services.settings_snapshot_service.AgentRegistryRepository")
    @patch("services.settings_snapshot_service.SessionLocal")
    @patch("services.settings_snapshot_service.get_agent_discovery_service")
    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_configured_agent_entries_carry_no_unconfigured_marker(
        self,
        mock_cmd_discovery,
        mock_get_secret,
        mock_family_discovery,
        mock_agent_discovery,
        mock_session_local,
        mock_repo_cls,
        mock_service_map,
    ):
        mock_cmd_service = MagicMock()
        mock_cmd_service.get_all_commands.return_value = {}
        mock_cmd_service.get_failed_modules.return_value = {}
        mock_cmd_discovery.return_value = mock_cmd_service

        mock_family_service = MagicMock()
        mock_family_service.get_all_families_for_snapshot.return_value = {}
        mock_family_discovery.return_value = mock_family_service

        cal = _make_mock_agent("calendar_alerts", "Calendar reminders")
        self._agent_mocks(
            mock_agent_discovery, mock_repo_cls, mock_service_map,
            agents={"calendar_alerts": cal},
        )
        mock_get_secret.return_value = None

        snapshot = build_snapshot()

        entry = next(a for a in snapshot["agents"] if a["agent_name"] == "calendar_alerts")
        assert "unconfigured" not in entry
        assert "missing_secrets" not in entry

    @patch("services.settings_snapshot_service._build_agent_to_service_map")
    @patch("services.settings_snapshot_service.AgentRegistryRepository")
    @patch("services.settings_snapshot_service.SessionLocal")
    @patch("services.settings_snapshot_service.get_agent_discovery_service")
    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_failed_agent_modules_emit_synthetic_entries(
        self,
        mock_cmd_discovery,
        mock_get_secret,
        mock_family_discovery,
        mock_agent_discovery,
        mock_session_local,
        mock_repo_cls,
        mock_service_map,
    ):
        mock_cmd_service = MagicMock()
        mock_cmd_service.get_all_commands.return_value = {}
        mock_cmd_service.get_failed_modules.return_value = {}
        mock_cmd_discovery.return_value = mock_cmd_service

        mock_family_service = MagicMock()
        mock_family_service.get_all_families_for_snapshot.return_value = {}
        mock_family_discovery.return_value = mock_family_service

        long_error = "cannot import name 'JarvisInbox' from 'jarvis_command_sdk'" + "x" * 300
        self._agent_mocks(
            mock_agent_discovery, mock_repo_cls, mock_service_map,
            failed={"email_alerts": long_error},
        )
        mock_get_secret.return_value = None

        snapshot = build_snapshot()

        entry = next(a for a in snapshot["agents"] if a["agent_name"] == "email_alerts")
        assert entry["description"] == ""
        assert entry["enabled"] is False
        assert entry["secrets"] == []
        assert len(entry["_errors"]) == 1
        tag = entry["_errors"][0]
        assert tag.startswith("import_failed: cannot import name 'JarvisInbox'")
        # Error text is truncated to 200 chars after the tag prefix.
        assert len(tag) == len("import_failed: ") + 200

    @patch("services.settings_snapshot_service.get_agent_discovery_service")
    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_failed_command_modules_emit_synthetic_entries(
        self,
        mock_cmd_discovery,
        mock_get_secret,
        mock_family_discovery,
        mock_agent_discovery,
    ):
        mock_cmd_service = MagicMock()
        mock_cmd_service.get_all_commands.return_value = {}
        mock_cmd_service.get_failed_modules.return_value = {"email": "ImportError: nope"}
        mock_cmd_discovery.return_value = mock_cmd_service

        mock_family_service = MagicMock()
        mock_family_service.get_all_families_for_snapshot.return_value = {}
        mock_family_discovery.return_value = mock_family_service

        agent_service = MagicMock()
        agent_service.get_all_agents.return_value = {}
        agent_service.get_unconfigured_agents.return_value = {}
        agent_service.get_failed_modules.return_value = {}
        mock_agent_discovery.return_value = agent_service

        snapshot = build_snapshot()

        entry = next(c for c in snapshot["commands"] if c["command_name"] == "email")
        assert entry["description"] == ""
        assert entry["secrets"] == []
        assert entry["enabled"] is False
        assert entry["_errors"] == ["import_failed: ImportError: nope"]

    @patch("services.settings_snapshot_service.get_agent_discovery_service")
    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_discovery_services_without_registries_are_tolerated(
        self,
        mock_cmd_discovery,
        mock_get_secret,
        mock_family_discovery,
        mock_agent_discovery,
    ):
        """A discovery service whose registry accessors misbehave (or return
        non-dicts) must not break the snapshot."""
        mock_cmd_service = MagicMock()
        mock_cmd_service.get_all_commands.return_value = {}
        mock_cmd_service.get_failed_modules.side_effect = RuntimeError("nope")
        mock_cmd_discovery.return_value = mock_cmd_service

        mock_family_service = MagicMock()
        mock_family_service.get_all_families_for_snapshot.return_value = {}
        mock_family_discovery.return_value = mock_family_service

        agent_service = MagicMock()
        agent_service.get_all_agents.return_value = {}
        agent_service.get_unconfigured_agents.side_effect = AttributeError("missing")
        agent_service.get_failed_modules.side_effect = AttributeError("missing")
        mock_agent_discovery.return_value = agent_service

        snapshot = build_snapshot()

        assert snapshot["commands"] == []
        assert snapshot["agents"] == []


class TestDeviceFamiliesInSnapshot:
    """Tests for device_families in build_snapshot()."""

    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_snapshot_includes_device_families(
        self, mock_discovery, mock_get_secret, mock_family_discovery
    ):
        # Set up empty commands
        mock_cmd_service = MagicMock()
        mock_cmd_service.get_all_commands.return_value = {}
        mock_discovery.return_value = mock_cmd_service

        # Set up a device family with a secret
        api_key_secret = _make_mock_secret(
            "GOVEE_API_KEY", "integration", "Govee API key", "string", True
        )
        api_key_secret.is_sensitive = True
        api_key_secret.friendly_name = "Govee API Key"

        govee = _make_mock_family(
            protocol_name="govee",
            friendly_name="Govee",
            description="Govee smart devices (LAN + cloud control)",
            connection_type="hybrid",
            supported_domains=["switch", "light"],
            secrets=[api_key_secret],
            missing_secrets=["GOVEE_API_KEY"],
        )

        mock_family_service = MagicMock()
        mock_family_service.get_all_families_for_snapshot.return_value = {"govee": govee}
        mock_family_discovery.return_value = mock_family_service

        mock_get_secret.return_value = None  # GOVEE_API_KEY not set

        snapshot = build_snapshot()

        assert "device_families" in snapshot
        assert len(snapshot["device_families"]) == 1

        family = snapshot["device_families"][0]
        assert family["family_name"] == "govee"
        assert family["friendly_name"] == "Govee"
        assert family["description"] == "Govee smart devices (LAN + cloud control)"
        assert family["connection_type"] == "hybrid"
        assert family["supported_domains"] == ["switch", "light"]
        assert family["is_configured"] is False
        assert family["is_custom"] is False  # MagicMock module != custom_families
        assert len(family["secrets"]) == 1
        assert family["secrets"][0]["key"] == "GOVEE_API_KEY"
        assert family["secrets"][0]["is_set"] is False
        # Verify supported_actions are serialized
        assert "supported_actions" in family
        assert len(family["supported_actions"]) == 2
        assert family["supported_actions"][0]["button_action"] == "turn_on"
        assert family["supported_actions"][1]["button_action"] == "turn_off"

    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_lan_family_with_no_secrets_is_configured(
        self, mock_discovery, mock_get_secret, mock_family_discovery
    ):
        mock_cmd_service = MagicMock()
        mock_cmd_service.get_all_commands.return_value = {}
        mock_discovery.return_value = mock_cmd_service

        lifx = _make_mock_family(
            protocol_name="lifx",
            friendly_name="LIFX",
            description="LIFX smart lights (LAN control)",
            connection_type="lan",
            supported_domains=["light"],
            secrets=[],
            missing_secrets=[],  # no secrets = configured
        )

        mock_family_service = MagicMock()
        mock_family_service.get_all_families_for_snapshot.return_value = {"lifx": lifx}
        mock_family_discovery.return_value = mock_family_service

        snapshot = build_snapshot()

        family = snapshot["device_families"][0]
        assert family["family_name"] == "lifx"
        assert family["is_configured"] is True
        assert family["secrets"] == []

    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_snapshot_includes_family_authentication(
        self, mock_discovery, mock_get_secret, mock_family_discovery
    ):
        mock_cmd_service = MagicMock()
        mock_cmd_service.get_all_commands.return_value = {}
        mock_discovery.return_value = mock_cmd_service

        mock_auth = MagicMock()
        mock_auth.to_dict.return_value = {
            "type": "oauth",
            "provider": "nest",
            "friendly_name": "Google Nest",
            "client_id": "nest-client-id",
            "keys": ["access_token"],
        }

        nest = _make_mock_family(
            protocol_name="nest",
            friendly_name="Google Nest",
            description="Nest thermostat (cloud)",
            connection_type="cloud",
            supported_domains=["climate"],
            authentication=mock_auth,
        )

        mock_family_service = MagicMock()
        mock_family_service.get_all_families_for_snapshot.return_value = {"nest": nest}
        mock_family_discovery.return_value = mock_family_service

        snapshot = build_snapshot()

        family = snapshot["device_families"][0]
        assert "authentication" in family
        assert family["authentication"]["provider"] == "nest"


class TestSnapshotAuthStatus:
    """Entries with authentication carry the command_auth re-auth flag (#404)."""

    def _snapshot_with_family(self, mock_discovery, mock_family_discovery, statuses):
        from services.command_auth_service import CommandAuthStatus

        mock_discovery.return_value.get_all_commands.return_value = {}
        mock_auth = MagicMock()
        mock_auth.to_dict.return_value = {"type": "oauth", "provider": "nest"}
        nest = _make_mock_family(
            protocol_name="nest", friendly_name="Google Nest", description="Nest",
            connection_type="cloud", supported_domains=["climate"], authentication=mock_auth,
        )
        mock_family_discovery.return_value.get_all_families_for_snapshot.return_value = {"nest": nest}
        rows = [CommandAuthStatus(p, needs, err, None, None) for p, needs, err in statuses]
        with patch("services.command_auth_service.get_all_auth_statuses", return_value=rows):
            return build_snapshot()["device_families"][0]

    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_flagged_provider_needs_auth(self, mock_discovery, _secret, mock_family_discovery):
        family = self._snapshot_with_family(
            mock_discovery, mock_family_discovery, [("nest", True, "Refresh rejected (400)")]
        )
        assert family["needs_auth"] is True
        assert family["auth_error"] == "Refresh rejected (400)"

    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_unflagged_provider_does_not(self, mock_discovery, _secret, mock_family_discovery):
        family = self._snapshot_with_family(
            mock_discovery, mock_family_discovery, [("spotify", True, "x"), ("nest", False, None)]
        )
        assert family["needs_auth"] is False
        assert "auth_error" not in family

    @patch("services.settings_snapshot_service.get_command_discovery_service")
    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    def test_command_entry_carries_flag(self, _secret, mock_family_discovery, mock_discovery):
        from services.command_auth_service import CommandAuthStatus

        cmd = _make_mock_command("get_calendar_events", "Calendar", [])
        cmd.authentication = MagicMock()
        cmd.authentication.to_dict.return_value = {"type": "oauth", "provider": "google"}
        mock_discovery.return_value.get_all_commands.return_value = {"get_calendar_events": cmd}
        mock_family_discovery.return_value.get_all_families_for_snapshot.return_value = {}
        rows = [CommandAuthStatus("google", True, "Token refresh failed", None, None)]
        with patch("services.command_auth_service.get_all_auth_statuses", return_value=rows):
            entry = build_snapshot()["commands"][0]
        assert entry["needs_auth"] is True
        assert entry["auth_error"] == "Token refresh failed"

class TestEncryptSnapshot:
    """Tests for encrypt_snapshot()."""

    @patch("services.settings_snapshot_service.get_k2")
    def test_encrypts_and_returns_components(self, mock_get_k2):
        from utils.encryption_utils import K2Data
        from datetime import datetime

        k2_raw = os.urandom(32)
        mock_get_k2.return_value = K2Data(
            k2=k2_raw, kid="k2-dev-test", created_at=datetime.now()
        )

        snapshot = {"schema_version": 1, "commands": []}
        result = encrypt_snapshot(snapshot, "node-123")

        assert "ciphertext" in result
        assert "nonce" in result
        assert "tag" in result
        # All values should be non-empty base64url strings
        for key in ("ciphertext", "nonce", "tag"):
            assert len(result[key]) > 0
            assert "+" not in result[key]  # base64url uses - not +
            assert "/" not in result[key]  # base64url uses _ not /

    @patch("services.settings_snapshot_service.get_k2")
    def test_encrypt_raises_without_k2(self, mock_get_k2):
        mock_get_k2.return_value = None
        with pytest.raises(ValueError, match="K2 key not available"):
            encrypt_snapshot({}, "node-123")

    @patch("services.settings_snapshot_service.get_k2")
    def test_encrypted_snapshot_can_be_decrypted(self, mock_get_k2):
        """Round-trip: encrypt then decrypt to verify correctness."""
        import base64
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from datetime import datetime
        from utils.encryption_utils import K2Data

        k2_raw = os.urandom(32)
        mock_get_k2.return_value = K2Data(
            k2=k2_raw, kid="k2-dev-test", created_at=datetime.now()
        )

        snapshot = {"schema_version": 1, "commands": [{"command_name": "test"}]}
        node_id = "node-456"
        encrypted = encrypt_snapshot(snapshot, node_id)

        # Decrypt
        def _b64url_decode(s: str) -> bytes:
            padding = (4 - len(s) % 4) % 4
            return base64.urlsafe_b64decode(s + "=" * padding)

        ct = _b64url_decode(encrypted["ciphertext"])
        nonce = _b64url_decode(encrypted["nonce"])
        tag = _b64url_decode(encrypted["tag"])
        aad = f"{node_id}:settings:snapshot".encode("utf-8")

        aesgcm = AESGCM(k2_raw)
        plaintext_b64url = aesgcm.decrypt(nonce, ct + tag, aad).decode("utf-8")

        # Decode the base64url-encoded JSON
        plaintext_json = _b64url_decode(plaintext_b64url)
        decrypted = json.loads(plaintext_json)

        assert decrypted == snapshot


class TestUploadSnapshot:
    """Tests for upload_snapshot()."""

    @patch("services.settings_snapshot_service.RestClient")
    @patch("services.settings_snapshot_service.get_command_center_url")
    def test_upload_success(self, mock_cc_url, mock_rest):
        mock_cc_url.return_value = "http://localhost:7703"
        mock_rest.put.return_value = {"status": "ok"}

        result = upload_snapshot("node-1", "req-1", {"ciphertext": "ct", "nonce": "n", "tag": "t"})
        assert result is True
        mock_rest.put.assert_called_once()

    @patch("services.settings_snapshot_service.RestClient")
    @patch("services.settings_snapshot_service.get_command_center_url")
    def test_upload_failure_returns_false(self, mock_cc_url, mock_rest):
        mock_cc_url.return_value = "http://localhost:7703"
        mock_rest.put.return_value = None

        result = upload_snapshot("node-1", "req-1", {"ciphertext": "ct", "nonce": "n", "tag": "t"})
        assert result is False

    @patch("services.settings_snapshot_service.get_command_center_url")
    def test_upload_no_cc_url_returns_false(self, mock_cc_url):
        mock_cc_url.return_value = ""
        result = upload_snapshot("node-1", "req-1", {})
        assert result is False


class TestHandleSnapshotRequest:
    """Tests for handle_snapshot_request() full flow."""

    @patch("services.settings_snapshot_service.upload_snapshot")
    @patch("services.settings_snapshot_service.encrypt_snapshot")
    @patch("services.settings_snapshot_service.build_snapshot")
    @patch("services.settings_snapshot_service.RestClient")
    @patch("services.settings_snapshot_service.get_command_center_url")
    @patch("services.settings_snapshot_service.Config")
    def test_full_flow_success(
        self, mock_config, mock_cc_url, mock_rest, mock_build, mock_encrypt, mock_upload
    ):
        mock_config.get_str.return_value = "node-1"
        mock_cc_url.return_value = "http://localhost:7703"
        mock_rest.get.return_value = {"status": "pending"}
        mock_build.return_value = {"schema_version": 1, "commands": []}
        mock_encrypt.return_value = {"ciphertext": "ct", "nonce": "n", "tag": "t"}
        mock_upload.return_value = True

        result = handle_snapshot_request("req-123")
        assert result is True
        mock_build.assert_called_once()
        mock_encrypt.assert_called_once()
        mock_upload.assert_called_once()

    @patch("services.settings_snapshot_service.get_command_center_url")
    @patch("services.settings_snapshot_service.Config")
    def test_missing_node_id_returns_false(self, mock_config, mock_cc_url):
        mock_config.get_str.return_value = ""
        result = handle_snapshot_request("req-123")
        assert result is False

    @patch("services.settings_snapshot_service.RestClient")
    @patch("services.settings_snapshot_service.get_command_center_url")
    @patch("services.settings_snapshot_service.Config")
    def test_confirmation_failure_returns_false(self, mock_config, mock_cc_url, mock_rest):
        mock_config.get_str.return_value = "node-1"
        mock_cc_url.return_value = "http://localhost:7703"
        mock_rest.get.return_value = None

        result = handle_snapshot_request("req-123")
        assert result is False

    @patch("services.settings_snapshot_service.encrypt_snapshot")
    @patch("services.settings_snapshot_service.build_snapshot")
    @patch("services.settings_snapshot_service.RestClient")
    @patch("services.settings_snapshot_service.get_command_center_url")
    @patch("services.settings_snapshot_service.Config")
    def test_encryption_failure_returns_false(
        self, mock_config, mock_cc_url, mock_rest, mock_build, mock_encrypt
    ):
        mock_config.get_str.return_value = "node-1"
        mock_cc_url.return_value = "http://localhost:7703"
        mock_rest.get.return_value = {"status": "pending"}
        mock_build.return_value = {"schema_version": 1, "commands": []}
        mock_encrypt.side_effect = ValueError("K2 key not available")

        result = handle_snapshot_request("req-123")
        assert result is False


class TestNodeConfigPolicyKeys:
    """node_config must expose the PR #40 consent gates so the mobile app
    can render the toggles (read-only here; writes arrive only via the K2
    node_config push)."""

    def _mock_services(self, mock_discovery, mock_family_discovery):
        family = MagicMock()
        family.get_all_families_for_snapshot.return_value = {}
        mock_family_discovery.return_value = family
        svc = MagicMock()
        svc.get_all_commands.return_value = {}
        mock_discovery.return_value = svc

    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_policy_gates_default_off(
        self, mock_discovery, mock_get_secret, mock_family_discovery, tmp_path, monkeypatch
    ):
        self._mock_services(mock_discovery, mock_family_discovery)
        cfg = tmp_path / "config.json"
        cfg.write_text("{}")
        monkeypatch.setenv("CONFIG_PATH", str(cfg))
        monkeypatch.delenv("JARVIS_ALLOW_UPDATES", raising=False)
        monkeypatch.delenv("JARVIS_WAKE_WORD_MODEL_AUTODOWNLOAD_ENABLED", raising=False)

        node_config = build_snapshot()["node_config"]
        assert node_config["allow_updates"] is False
        assert node_config["wake_word_model_autodownload_enabled"] is False
        assert node_config["release_track"] == "stable"

    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_policy_gates_reflect_configured_values(
        self, mock_discovery, mock_get_secret, mock_family_discovery, tmp_path, monkeypatch
    ):
        self._mock_services(mock_discovery, mock_family_discovery)
        import json as _json
        cfg = tmp_path / "config.json"
        cfg.write_text(_json.dumps({
            "allow_updates": True,
            "wake_word_model_autodownload_enabled": True,
            "release_track": "dev",
        }))
        monkeypatch.setenv("CONFIG_PATH", str(cfg))

        node_config = build_snapshot()["node_config"]
        assert node_config["allow_updates"] is True
        assert node_config["wake_word_model_autodownload_enabled"] is True
        assert node_config["release_track"] == "dev"


class TestAgentUserScopedSecrets:
    """Agent secrets are resolved for the requesting user, exactly like command
    secrets.

    An agent that re-declares a command's user-scoped key (e.g. calendar_alerts
    re-declaring CALENDAR_USERNAME) shares one storage slot with that command.
    Building the agent's entry with user_id=None looked the key up with no user
    context, so it always came back is_set=False with no value — mobile showed
    a blank, apparently-unconfigured field for a credential that was set.
    """

    def _agent_mocks(self, mock_agent_discovery, mock_repo_cls, mock_service_map,
                     *, agents=None, unconfigured=None):
        agent_service = MagicMock()
        agent_service.get_all_agents.return_value = agents or {}
        agent_service.get_unconfigured_agents.return_value = unconfigured or {}
        agent_service.get_failed_modules.return_value = {}
        mock_agent_discovery.return_value = agent_service

        mock_repo = MagicMock()
        mock_repo.get_all.return_value = {}
        mock_repo_cls.return_value = mock_repo

        mock_service_map.return_value = {}

    @staticmethod
    def _secret_lookup(key, scope, user_id=None):
        """Only user 7 has a calendar username stored."""
        if key == "CALENDAR_USERNAME" and scope == "user" and user_id == 7:
            return "alex@example.com"
        return None

    @patch("services.settings_snapshot_service._build_agent_to_service_map")
    @patch("services.settings_snapshot_service.AgentRegistryRepository")
    @patch("services.settings_snapshot_service.SessionLocal")
    @patch("services.settings_snapshot_service.get_agent_discovery_service")
    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_agent_user_scoped_secret_resolves_for_requesting_user(
        self, mock_cmd_discovery, mock_get_secret, mock_family_discovery,
        mock_agent_discovery, mock_session_local, mock_repo_cls, mock_service_map,
    ):
        mock_cmd_service = MagicMock()
        mock_cmd_service.get_all_commands.return_value = {}
        mock_cmd_discovery.return_value = mock_cmd_service

        mock_family_service = MagicMock()
        mock_family_service.get_all_families_for_snapshot.return_value = {}
        mock_family_discovery.return_value = mock_family_service

        mock_get_secret.side_effect = self._secret_lookup

        agent = _make_mock_agent("calendar_alerts", "Calendar reminders")
        agent.required_secrets = [
            _make_mock_secret(
                "CALENDAR_USERNAME", "user", "Apple ID", "string", False
            )
        ]
        self._agent_mocks(
            mock_agent_discovery, mock_repo_cls, mock_service_map,
            agents={"calendar_alerts": agent},
        )

        snapshot = build_snapshot(user_id=7)

        secret = snapshot["agents"][0]["secrets"][0]
        assert secret["key"] == "CALENDAR_USERNAME"
        assert secret["is_set"] is True

    @patch("services.settings_snapshot_service._build_agent_to_service_map")
    @patch("services.settings_snapshot_service.AgentRegistryRepository")
    @patch("services.settings_snapshot_service.SessionLocal")
    @patch("services.settings_snapshot_service.get_agent_discovery_service")
    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_other_users_secret_stays_unset(
        self, mock_cmd_discovery, mock_get_secret, mock_family_discovery,
        mock_agent_discovery, mock_session_local, mock_repo_cls, mock_service_map,
    ):
        mock_cmd_service = MagicMock()
        mock_cmd_service.get_all_commands.return_value = {}
        mock_cmd_discovery.return_value = mock_cmd_service

        mock_family_service = MagicMock()
        mock_family_service.get_all_families_for_snapshot.return_value = {}
        mock_family_discovery.return_value = mock_family_service

        mock_get_secret.side_effect = self._secret_lookup

        agent = _make_mock_agent("calendar_alerts", "Calendar reminders")
        agent.required_secrets = [
            _make_mock_secret(
                "CALENDAR_USERNAME", "user", "Apple ID", "string", False
            )
        ]
        self._agent_mocks(
            mock_agent_discovery, mock_repo_cls, mock_service_map,
            agents={"calendar_alerts": agent},
        )

        snapshot = build_snapshot(user_id=8)

        assert snapshot["agents"][0]["secrets"][0]["is_set"] is False

    @patch("services.settings_snapshot_service._build_agent_to_service_map")
    @patch("services.settings_snapshot_service.AgentRegistryRepository")
    @patch("services.settings_snapshot_service.SessionLocal")
    @patch("services.settings_snapshot_service.get_agent_discovery_service")
    @patch("services.settings_snapshot_service.get_device_family_discovery_service")
    @patch("services.settings_snapshot_service.get_secret_value")
    @patch("services.settings_snapshot_service.get_command_discovery_service")
    def test_unconfigured_agent_path_also_resolves_for_the_user(
        self, mock_cmd_discovery, mock_get_secret, mock_family_discovery,
        mock_agent_discovery, mock_session_local, mock_repo_cls, mock_service_map,
    ):
        """The needs-setup listing builds its secrets separately — it must not
        regress back to a user-less lookup."""
        mock_cmd_service = MagicMock()
        mock_cmd_service.get_all_commands.return_value = {}
        mock_cmd_discovery.return_value = mock_cmd_service

        mock_family_service = MagicMock()
        mock_family_service.get_all_families_for_snapshot.return_value = {}
        mock_family_discovery.return_value = mock_family_service

        mock_get_secret.side_effect = self._secret_lookup

        agent = _make_mock_agent("calendar_alerts", "Calendar reminders")
        agent.required_secrets = [
            _make_mock_secret(
                "CALENDAR_USERNAME", "user", "Apple ID", "string", False
            )
        ]
        self._agent_mocks(
            mock_agent_discovery, mock_repo_cls, mock_service_map,
            unconfigured={"calendar_alerts": (agent, ["CALENDAR_PASSWORD"])},
        )

        snapshot = build_snapshot(user_id=7)

        entry = snapshot["agents"][0]
        assert entry["unconfigured"] is True
        assert entry["secrets"][0]["is_set"] is True


class TestSecretShowWhen:
    """show_when on a JarvisSecret reaches the snapshot entry (mobile hides the field otherwise)."""

    @patch("services.settings_snapshot_service.get_secret_value", return_value=None)
    def test_show_when_passed_through_and_absent_when_unset(self, _mock_get):
        from jarvis_command_sdk import JarvisSecret

        from services.settings_snapshot_service import _build_secrets_list

        secrets = [
            JarvisSecret("IMAP_HOST", "host", "integration", "string",
                         show_when={"EMAIL_PROVIDER": ["imap"]}),
            JarvisSecret("EMAIL_PROVIDER", "provider", "integration", "string"),
        ]
        entries = _build_secrets_list(
            secrets, include_values=False, user_id=None, log_ctx={}, errors=[]
        )

        assert entries[0]["show_when"] == {"EMAIL_PROVIDER": ["imap"]}
        assert "show_when" not in entries[1]
