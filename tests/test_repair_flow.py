"""Tests for the extended-unreachable repair fix flow."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import patch

from homeassistant import config_entries
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

from custom_components.raritan.api import RaritanConnectionError
from custom_components.raritan.const import (
    CONF_CA_BUNDLE,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_USERNAME,
    CONF_VERIFY_TLS,
    DOMAIN,
    ISSUE_UNREACHABLE_EXTENDED,
)
from custom_components.raritan.repairs import create_unreachable_issue

if TYPE_CHECKING:
    from unittest.mock import MagicMock

    from homeassistant.components.repairs.models import RepairsFlowResult
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


async def _setup(hass: HomeAssistant) -> ConfigEntry:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={
            CONF_HOST: "10.0.0.1",
            CONF_USERNAME: "admin",
            CONF_PASSWORD: "secret",
            CONF_VERIFY_TLS: True,
        },
    )
    await hass.async_block_till_done()
    return hass.config_entries.async_entries(DOMAIN)[0]


async def _start_flow(hass: HomeAssistant, entry_id: str) -> RepairsFlowResult:
    """Open the fix flow the way the frontend does, through the repairs manager."""
    assert await async_setup_component(hass, "repairs", {})
    create_unreachable_issue(hass, entry_id=entry_id, host="10.0.0.1", minutes=67)
    manager = repairs_flow_manager(hass)
    return await manager.async_init(
        DOMAIN, context={"issue_id": f"{ISSUE_UNREACHABLE_EXTENDED}_{entry_id}"}
    )


async def _submit(hass: HomeAssistant, flow_id: str, user_input: dict) -> RepairsFlowResult:
    manager = repairs_flow_manager(hass)
    return await manager.async_configure(flow_id, user_input)


async def test_unreachable_issue_is_fixable(hass: HomeAssistant) -> None:
    create_unreachable_issue(hass, entry_id="abc", host="10.0.0.1", minutes=42)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"{ISSUE_UNREACHABLE_EXTENDED}_abc")
    assert issue is not None
    assert issue.is_fixable


async def test_fix_flow_opens_on_the_form(hass: HomeAssistant, mock_raritan: MagicMock) -> None:
    """Opening the flow shows the form; the injected issue_id is no submission."""
    entry = await _setup(hass)
    with patch("custom_components.raritan.config_flow.RaritanAPI") as api_cls:
        result = await _start_flow(hass, entry.entry_id)
        api_cls.assert_not_called()

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    assert result["errors"] == {}
    assert result["description_placeholders"] == {"host": "10.0.0.1"}
    assert set(result["data_schema"].schema) == {CONF_HOST, CONF_VERIFY_TLS, CONF_CA_BUNDLE}
    assert "issue_id" not in entry.data


async def test_fix_flow_updates_host_and_keeps_credentials(
    hass: HomeAssistant, mock_raritan: MagicMock
) -> None:
    entry = await _setup(hass)
    flow = await _start_flow(hass, entry.entry_id)

    result = await _submit(
        hass,
        flow["flow_id"],
        {CONF_HOST: " 10.0.0.99 ", CONF_VERIFY_TLS: True, CONF_CA_BUNDLE: ""},
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert dict(entry.data) == {
        CONF_HOST: "10.0.0.99",
        CONF_USERNAME: "admin",
        CONF_PASSWORD: "secret",
        CONF_VERIFY_TLS: True,
    }
    issue_id = f"{ISSUE_UNREACHABLE_EXTENDED}_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_fix_flow_reports_connection_error(
    hass: HomeAssistant, mock_raritan: MagicMock
) -> None:
    entry = await _setup(hass)
    flow = await _start_flow(hass, entry.entry_id)

    with patch("custom_components.raritan.config_flow.RaritanAPI") as api_cls:
        api_cls.return_value.probe_identity.side_effect = RaritanConnectionError("down")
        result = await _submit(
            hass, flow["flow_id"], {CONF_HOST: "10.0.0.99", CONF_VERIFY_TLS: True}
        )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    assert entry.data[CONF_HOST] == "10.0.0.1"


async def test_fix_flow_rejects_invalid_host(hass: HomeAssistant, mock_raritan: MagicMock) -> None:
    entry = await _setup(hass)
    flow = await _start_flow(hass, entry.entry_id)

    result = await _submit(hass, flow["flow_id"], {CONF_HOST: "http://x/", CONF_VERIFY_TLS: True})

    assert result["errors"] == {"base": "invalid_host"}


async def test_fix_flow_rejects_missing_ca_bundle(
    hass: HomeAssistant, mock_raritan: MagicMock
) -> None:
    entry = await _setup(hass)
    flow = await _start_flow(hass, entry.entry_id)

    result = await _submit(
        hass,
        flow["flow_id"],
        {CONF_HOST: "10.0.0.99", CONF_VERIFY_TLS: True, CONF_CA_BUNDLE: "/nope/ca.pem"},
    )

    assert result["errors"] == {"base": "ca_bundle_not_found"}


async def test_fix_flow_aborts_on_serial_mismatch(
    hass: HomeAssistant, mock_raritan: MagicMock
) -> None:
    entry = await _setup(hass)
    flow = await _start_flow(hass, entry.entry_id)

    with patch("custom_components.raritan.config_flow.RaritanAPI") as api_cls:
        api_cls.return_value.probe_identity.return_value = ("OTHER-SERIAL", "PX3")
        result = await _submit(
            hass, flow["flow_id"], {CONF_HOST: "10.0.0.99", CONF_VERIFY_TLS: True}
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "serial_mismatch"
    assert entry.data[CONF_HOST] == "10.0.0.1"
    issue_id = f"{ISSUE_UNREACHABLE_EXTENDED}_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None


async def test_fix_flow_aborts_when_entry_removed(
    hass: HomeAssistant, mock_raritan: MagicMock
) -> None:
    await _setup(hass)  # loads the integration, hence its repairs platform
    result = await _start_flow(hass, "missing")

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "entry_removed"
