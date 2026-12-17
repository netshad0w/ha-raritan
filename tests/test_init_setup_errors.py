"""Error-path tests for async_setup_entry."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.raritan.api import (
    RaritanAPIError,
    RaritanAuthError,
    RaritanConnectionError,
    RaritanTLSError,
)
from custom_components.raritan.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_USERNAME,
    CONF_VERIFY_TLS,
    DOMAIN,
    ISSUE_UNREACHABLE_EXTENDED,
    UNREACHABLE_REPAIR_THRESHOLD,
)
from custom_components.raritan.models import CapabilityMatrix

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_ENTRY_DATA = {
    CONF_HOST: "10.0.0.1",
    CONF_USERNAME: "admin",
    CONF_PASSWORD: "secret",
    CONF_VERIFY_TLS: True,
}


def _caps(firmware: str) -> CapabilityMatrix:
    return CapabilityMatrix(
        model="PX3",
        firmware=firmware,
        serial="TEST00000001",
        hw_revision=None,
        nb_inlets=1,
        outlet_ids=(),
        ocp_ids=(),
        env_sensor_ids=(),
        outlet_switching=False,
        outlet_metering=False,
    )


async def test_setup_probe_error_sets_retry(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=_ENTRY_DATA, unique_id="TEST00000001")
    entry.add_to_hass(hass)
    api = MagicMock()
    api.probe.side_effect = RaritanAPIError("unreachable")
    with patch("custom_components.raritan.RaritanAPI", return_value=api):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_setup_unreachable_long_enough_raises_repair(hass: HomeAssistant) -> None:
    """An entry stuck in setup retry gets the fixable repair too, and loses
    its streak once a probe gets through."""
    entry = MockConfigEntry(domain=DOMAIN, data=_ENTRY_DATA, unique_id="TEST00000001")
    entry.add_to_hass(hass)
    issue_id = f"{ISSUE_UNREACHABLE_EXTENDED}_{entry.entry_id}"
    api = MagicMock()
    api.probe.side_effect = RaritanConnectionError("Name does not resolve")
    start = hass.loop.time()
    with (
        patch("custom_components.raritan.RaritanAPI", return_value=api),
        patch.object(hass.loop, "time", return_value=start),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None

    with (
        patch("custom_components.raritan.RaritanAPI", return_value=api),
        patch.object(hass.loop, "time", return_value=start + UNREACHABLE_REPAIR_THRESHOLD),
    ):
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.is_fixable
    assert issue.translation_placeholders == {"host": "10.0.0.1", "minutes": "30"}

    api.probe.side_effect = None
    api.probe.return_value = _caps("3.0.0")
    with patch("custom_components.raritan.RaritanAPI", return_value=api):
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.entry_id not in hass.data["raritan_setup_unreachable_since"]


async def test_setup_auth_error_does_not_start_unreachable_streak(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=_ENTRY_DATA, unique_id="TEST00000001")
    entry.add_to_hass(hass)
    api = MagicMock()
    api.probe.side_effect = RaritanAuthError("401 Unauthorized")
    with patch("custom_components.raritan.RaritanAPI", return_value=api):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.entry_id not in hass.data.get("raritan_setup_unreachable_since", {})


async def _setup_at(
    hass: HomeAssistant, entry: MockConfigEntry, api: MagicMock, now: float
) -> None:
    with (
        patch("custom_components.raritan.RaritanAPI", return_value=api),
        patch.object(hass.loop, "time", return_value=now),
    ):
        if entry.state is ConfigEntryState.NOT_LOADED:
            await hass.config_entries.async_setup(entry.entry_id)
        else:
            await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()


async def test_setup_tls_timeout_counts_towards_repair(hass: HomeAssistant) -> None:
    """A host that accepts TCP but never finishes the handshake is as
    unreachable as one that refuses the connection."""
    entry = MockConfigEntry(domain=DOMAIN, data=_ENTRY_DATA, unique_id="TEST00000001")
    entry.add_to_hass(hass)
    api = MagicMock()
    api.probe.side_effect = RaritanTLSError("_ssl.c:1114: The handshake operation timed out")
    start = hass.loop.time()
    await _setup_at(hass, entry, api, start)
    await _setup_at(hass, entry, api, start + UNREACHABLE_REPAIR_THRESHOLD)
    issue_id = f"{ISSUE_UNREACHABLE_EXTENDED}_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None


async def test_setup_new_host_restarts_unreachable_streak(hass: HomeAssistant) -> None:
    """After the fix flow or reconfigure saves a new address, one failed probe
    must not bring the repair straight back with the old streak."""
    entry = MockConfigEntry(domain=DOMAIN, data=_ENTRY_DATA, unique_id="TEST00000001")
    entry.add_to_hass(hass)
    api = MagicMock()
    api.probe.side_effect = RaritanConnectionError("Name does not resolve")
    start = hass.loop.time()
    await _setup_at(hass, entry, api, start)
    hass.config_entries.async_update_entry(entry, data={**_ENTRY_DATA, CONF_HOST: "10.0.0.2"})
    await _setup_at(hass, entry, api, start + UNREACHABLE_REPAIR_THRESHOLD)
    issue_id = f"{ISSUE_UNREACHABLE_EXTENDED}_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_removing_entry_clears_its_repairs(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=_ENTRY_DATA, unique_id="TEST00000001")
    entry.add_to_hass(hass)
    api = MagicMock()
    api.probe.side_effect = RaritanConnectionError("Name does not resolve")
    start = hass.loop.time()
    await _setup_at(hass, entry, api, start)
    await _setup_at(hass, entry, api, start + UNREACHABLE_REPAIR_THRESHOLD)
    issue_id = f"{ISSUE_UNREACHABLE_EXTENDED}_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    assert entry.entry_id not in hass.data["raritan_setup_unreachable_since"]


async def test_setup_firmware_too_old_sets_retry_and_creates_issue(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=_ENTRY_DATA, unique_id="TEST00000001")
    entry.add_to_hass(hass)
    api = MagicMock()
    api.probe.return_value = _caps("3.0.0")
    with patch("custom_components.raritan.RaritanAPI", return_value=api):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    issues = ir.async_get(hass)
    assert any("firmware_below_minimum" in issue_id for (_domain, issue_id) in issues.issues)


async def test_setup_with_tls_disabled_creates_issue(
    hass: HomeAssistant, mock_raritan: MagicMock
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={**_ENTRY_DATA, CONF_VERIFY_TLS: False},
    )
    await hass.async_block_till_done()
    issues = ir.async_get(hass)
    assert any("tls_verification_disabled" in issue_id for (_domain, issue_id) in issues.issues)
