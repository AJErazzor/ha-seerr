"""Phone notifications with Approve / Decline buttons, Home Assistant sidebar
notifications, and the new-request event."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

from .const import CONF_HA_NOTIFICATIONS, CONF_NOTIFY_SERVICES, DOMAIN, EVENT_NEW_REQUEST
from .coordinator import AlreadyHandled, SeerrCoordinator
from .models import season_text

_LOGGER = logging.getLogger(__name__)

STORE_VERSION = 1
MOBILE_ACTION_EVENT = "mobile_app_notification_action"


def _tag(request_id: int) -> str:
    return f"seerr_request_{request_id}"


def _describe(request: dict[str, Any]) -> tuple[str, str]:
    """Title and message for a request, the same on phones and in the sidebar."""
    name = request["title"] + (f" ({request['year']})" if request.get("year") else "")
    extras = []
    if request["type"] == "tv" and request.get("seasons"):
        extras.append(season_text(request["seasons"]))
    if request.get("is4k"):
        extras.append("4K")
    message = f"{request['requested_by']} requested {name}"
    if extras:
        message += " · " + ", ".join(extras)
    kind = "TV" if request["type"] == "tv" else "movie"
    return f"New {kind} request", message


class SeerrNotifier:
    """Watches for new requests, sends notifications and handles button taps."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, coordinator: SeerrCoordinator) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self._services: list[str] = [
            s.removeprefix("notify.") for s in entry.options.get(CONF_NOTIFY_SERVICES, [])
        ]
        self._sidebar: bool = entry.options.get(CONF_HA_NOTIFICATIONS, False)
        self._in_sidebar: set[int] = set()  # requests with a sidebar notification
        self._prefix = f"SEERR_{entry.entry_id[:8].upper()}_"
        self._store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self._known: set[int] | None = None  # None = first run ever
        self._notified: set[int] = set()
        self._keep: set[int] = set()  # confirmations we must not clear
        self._lock = asyncio.Lock()
        self._unsubs: list[CALLBACK_TYPE] = []

    async def async_start(self) -> None:
        stored = await self._store.async_load()
        if stored is not None:
            self._known = set(stored.get("known", []))
            self._notified = set(stored.get("notified", []))
        self._unsubs.append(self.coordinator.async_add_listener(self._on_update))
        self._unsubs.append(self.hass.bus.async_listen(MOBILE_ACTION_EVENT, self._on_action))
        await self._process()

    @callback
    def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        # Setting changed or integration removed: don't leave old ones behind.
        self._sync_sidebar({})

    @callback
    def _on_update(self) -> None:
        self.hass.async_create_task(self._process())

    async def _process(self) -> None:
        async with self._lock:
            data = self.coordinator.data
            if data is None:
                return
            current = {r["id"]: r for r in data.pending}
            if self._sidebar:
                self._sync_sidebar(current)

            if self._known is None:
                # First time ever: don't spam notifications for an existing backlog.
                self._known = set(current)
                await self._save()
                return

            for request_id, request in current.items():
                if request_id in self._known:
                    continue
                self.hass.bus.async_fire(EVENT_NEW_REQUEST, dict(request))
                if self._services:
                    await self._send_request(request)
                    self._notified.add(request_id)

            # Requests handled elsewhere (Seerr UI, the card): clear their notification.
            gone = self._notified - set(current)
            for request_id in gone:
                if request_id in self._keep:
                    self._keep.discard(request_id)
                else:
                    await self._send_all(
                        {"message": "clear_notification", "data": {"tag": _tag(request_id)}}
                    )
            self._notified -= gone
            self._known = set(current)
            await self._save()

    @callback
    def _sync_sidebar(self, current: dict[int, dict[str, Any]]) -> None:
        """Make the sidebar match the waiting requests.

        Home Assistant forgets these notifications on a restart, so requests still
        waiting are shown again. One the user dismisses stays away until then.
        """
        for request_id in current.keys() - self._in_sidebar:
            request = current[request_id]
            title, message = _describe(request)
            if request.get("seerr_url"):
                message += f"\n\n[Open in Seerr]({request['seerr_url']})"
            persistent_notification.async_create(self.hass, message, title, _tag(request_id))
        for request_id in self._in_sidebar - current.keys():
            persistent_notification.async_dismiss(self.hass, _tag(request_id))
        self._in_sidebar = set(current)

    async def _save(self) -> None:
        await self._store.async_save(
            {"known": sorted(self._known or []), "notified": sorted(self._notified)}
        )

    async def _send_all(self, payload: dict[str, Any]) -> None:
        for service in self._services:
            if not self.hass.services.has_service("notify", service):
                _LOGGER.warning("Notify service notify.%s not found", service)
                continue
            try:
                await self.hass.services.async_call("notify", service, payload, blocking=True)
            except HomeAssistantError as err:
                _LOGGER.warning("Sending to notify.%s failed: %s", service, err)

    async def _send_request(self, request: dict[str, Any]) -> None:
        request_id = request["id"]
        title, message = _describe(request)
        data: dict[str, Any] = {
            "tag": _tag(request_id),
            "group": "seerr-requests",
            "actions": [
                {"action": f"{self._prefix}APPROVE_{request_id}", "title": "Approve"},
                {
                    "action": f"{self._prefix}DECLINE_{request_id}",
                    "title": "Decline",
                    "destructive": True,
                },
            ],
        }
        if request.get("poster"):
            data["image"] = request["poster"]
        if request.get("seerr_url"):
            data["url"] = request["seerr_url"]  # iOS
            data["clickAction"] = request["seerr_url"]  # Android

        await self._send_all({"title": title, "message": message, "data": data})

    async def _on_action(self, event: Event) -> None:
        action = str(event.data.get("action", ""))
        if not action.startswith(self._prefix):
            return
        verb, _, raw_id = action[len(self._prefix):].partition("_")
        try:
            request_id = int(raw_id)
        except ValueError:
            return
        if verb not in ("APPROVE", "DECLINE"):
            return

        self._keep.add(request_id)
        try:
            title = await self.coordinator.async_act(
                request_id, verb.lower(), source="notification"
            )
            message = f"✅ Approved: {title}" if verb == "APPROVE" else f"❌ Declined: {title}"
        except AlreadyHandled as err:
            message = str(err)
        except HomeAssistantError as err:
            self._keep.discard(request_id)
            message = str(err)
        await self._send_all(
            {"title": "Seerr", "message": message, "data": {"tag": _tag(request_id)}}
        )
