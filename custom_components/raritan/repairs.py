"""Repair-issue lifecycle helpers.

Issue IDs are keyed by ``entry_id`` (an opaque ULID), not by the PDU serial,
because HA's diagnostics framework auto-includes the issue registry entries
for the domain in every config-entry diagnostics dump. A serial in the
issue_id would leak an identifier that the rest of the diagnostics carefully
redacts.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import probatio
from homeassistant.components.repairs import RepairsFlow
from homeassistant.const import CONF_HOST
from homeassistant.helpers import issue_registry as ir

from .config_flow import async_validate_connection
from .const import (
    CONF_CA_BUNDLE,
    CONF_VERIFY_TLS,
    DEFAULT_VERIFY_TLS,
    DOMAIN,
    ISSUE_FIRMWARE_TOO_OLD,
    ISSUE_TLS_DISABLED,
    ISSUE_UNREACHABLE_EXTENDED,
)

if TYPE_CHECKING:
    from homeassistant.components.repairs.models import RepairsFlowResult
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


def create_tls_disabled_issue(hass: HomeAssistant, *, entry_id: str, host: str) -> None:
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{ISSUE_TLS_DISABLED}_{entry_id}",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_TLS_DISABLED,
        # Only `host` is exposed in placeholders. Serial intentionally omitted:
        # placeholders are persisted to issues.json and surfaced verbatim in
        # diagnostics dumps that users paste into public bug reports. The
        # repair UI already shows the integration entry context so the user
        # still knows which PDU is affected.
        translation_placeholders={"host": host},
        learn_more_url="https://github.com/netshad0w/ha-raritan#troubleshooting",
    )


def clear_tls_disabled_issue(hass: HomeAssistant, *, entry_id: str) -> None:
    ir.async_delete_issue(hass, DOMAIN, f"{ISSUE_TLS_DISABLED}_{entry_id}")


def create_firmware_too_old_issue(
    hass: HomeAssistant, *, entry_id: str, firmware: str, minimum: str
) -> None:
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{ISSUE_FIRMWARE_TOO_OLD}_{entry_id}",
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_FIRMWARE_TOO_OLD,
        # Serial intentionally omitted; see create_tls_disabled_issue.
        translation_placeholders={"firmware": firmware, "minimum": minimum},
        learn_more_url="https://github.com/netshad0w/ha-raritan#requirements",
    )


def clear_firmware_too_old_issue(hass: HomeAssistant, *, entry_id: str) -> None:
    ir.async_delete_issue(hass, DOMAIN, f"{ISSUE_FIRMWARE_TOO_OLD}_{entry_id}")


def create_unreachable_issue(
    hass: HomeAssistant, *, entry_id: str, host: str, minutes: int
) -> None:
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{ISSUE_UNREACHABLE_EXTENDED}_{entry_id}",
        # Fixable: the fix flow lets the user point the entry at a new
        # address (the usual cause after a DHCP lease change or re-IP).
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_UNREACHABLE_EXTENDED,
        # Serial intentionally omitted; see create_tls_disabled_issue.
        translation_placeholders={"host": host, "minutes": str(minutes)},
    )


def clear_unreachable_issue(hass: HomeAssistant, *, entry_id: str) -> None:
    ir.async_delete_issue(hass, DOMAIN, f"{ISSUE_UNREACHABLE_EXTENDED}_{entry_id}")


def cleanup_legacy_serial_keyed_issues(hass: HomeAssistant, *, serial: str) -> None:
    """Delete pre-1.0.1 issues whose IDs embedded the PDU serial.

    Earlier versions used ``f"{prefix}_{serial}"`` as the issue ID. Since
    1.0.1, IDs are keyed by ``entry_id``. This sweep keeps a long-lived
    install from accumulating two issues for the same condition after the
    upgrade, and removes the orphaned ID that still contains the serial.
    """
    registry = ir.async_get(hass)
    for prefix in (ISSUE_TLS_DISABLED, ISSUE_FIRMWARE_TOO_OLD, ISSUE_UNREACHABLE_EXTENDED):
        legacy_id = f"{prefix}_{serial}"
        if registry.async_get_issue(DOMAIN, legacy_id) is not None:
            ir.async_delete_issue(hass, DOMAIN, legacy_id)


_NETWORK_FIELDS = (CONF_HOST, CONF_VERIFY_TLS, CONF_CA_BUNDLE)


class UnreachableRepairFlow(RepairsFlow):
    """Edit the network settings of an entry whose PDU stopped answering.

    Only the address and TLS settings are asked for; the stored credentials
    are reused. The new settings are probed first, and the PDU behind them
    must report the serial the entry was created with.
    """

    def __init__(self, entry_id: str) -> None:
        self._entry_id = entry_id

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> RepairsFlowResult:
        entry: ConfigEntry | None = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return self.async_abort(reason="entry_removed")

        errors: dict[str, str] = {}
        # The repairs flow manager opens this step with ``{"issue_id": ...}``
        # as user_input, so only a submission carrying the host counts as
        # the form being sent, and only the form's own fields are kept.
        if user_input is not None and CONF_HOST in user_input:
            submitted = {k: v for k, v in user_input.items() if k in _NETWORK_FIELDS and v != ""}
            merged = {k: v for k, v in entry.data.items() if k != CONF_CA_BUNDLE} | submitted
            data, serial, error = await async_validate_connection(self.hass, merged)
            if error is not None:
                errors["base"] = error
            elif serial != entry.unique_id:
                return self.async_abort(reason="serial_mismatch")
            else:
                self.hass.config_entries.async_update_entry(entry, data=data)
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
                # The repairs flow manager deletes the issue on create_entry.
                return self.async_create_entry(data={})

        schema = probatio.Schema(
            {
                probatio.Required(CONF_HOST, default=entry.data[CONF_HOST]): str,
                probatio.Required(
                    CONF_VERIFY_TLS, default=entry.data.get(CONF_VERIFY_TLS, DEFAULT_VERIFY_TLS)
                ): bool,
                probatio.Optional(
                    CONF_CA_BUNDLE,
                    description={"suggested_value": entry.data.get(CONF_CA_BUNDLE)},
                ): str,
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            errors=errors,
            description_placeholders={"host": entry.data[CONF_HOST]},
        )


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, str | int | float | None] | None
) -> RepairsFlow:
    """Return the fix flow for a fixable issue of this integration.

    The only fixable issue is the extended-unreachable one, whose id ends
    with the entry_id.
    """
    return UnreachableRepairFlow(issue_id.removeprefix(f"{ISSUE_UNREACHABLE_EXTENDED}_"))
