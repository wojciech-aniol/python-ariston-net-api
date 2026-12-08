"""Ariston API"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from collections import deque
from collections.abc import Iterable
from typing import Any, NoReturn
from urllib.parse import urlsplit

import aiohttp
import requests

from .const import (
    ARISTON_API_URL,
    ARISTON_BSB_ZONES,
    ARISTON_BUS_ERRORS,
    ARISTON_DATA_ITEMS,
    ARISTON_LITE,
    ARISTON_LOGIN,
    ARISTON_MENU_ITEMS,
    ARISTON_PLANTS,
    ARISTON_REMOTE,
    ARISTON_REPORTS,
    ARISTON_TIME_PROGS,
    ARISTON_USER_AGENT,
    ARISTON_VELIS,
    ARISTON_WEB_COOKIE,
    ARISTON_WEB_LOGIN,
    ARISTON_WEB_METERING,
    ARISTON_WEB_USER_AGENT,
    BsbOperativeMode,
    BsbZoneMode,
    DeviceFeatures,
    DeviceProperties,
    LydosPlantMode,
    MenuItemNames,
    NuosSplitOperativeMode,
    PlantData,
    ThermostatProperties,
    WaterHeaterMode,
    ZoneAttribute,
)

_LOGGER = logging.getLogger(__name__)

# The cloud answers a 429 with "Requests are blocked for 66 seconds".
_BLOCKED_FOR = re.compile(r"blocked for (\d+) seconds?", re.IGNORECASE)
_DEFAULT_BLOCK_SECONDS = 60
# Block end (time.monotonic) per API URL and login. A new API object for
# the same account must see it too.
_blocked_until: dict[tuple[str, str], float] = {}
_AJAX_HEADERS = {"X-Requested-With": "XMLHttpRequest"}
# Some gateways answer 500 to the full data items request but not to
# smaller parts. These limit the part requests in one read and how long
# the parts are used before the full request is tried again.
_MAX_PART_REQUESTS = 4
_PARTS_SECONDS = 3600
# The parts are kept only after this many reads in a row with a 500 for
# the full request. One 500 can be a short cloud problem.
_KEEP_PARTS_AFTER = 2
# Part count and its end (time.monotonic) per API URL and gateway.
_data_item_parts: dict[tuple[str, str], tuple[int, float]] = {}
# Reads in a row with a 500 for the full request, per API URL and gateway.
_full_item_failures: dict[tuple[str, str], int] = {}


class ConnectionException(Exception):
    """When can not connect to Ariston cloud"""


def error_status(error: ConnectionException) -> int | None:
    """Get the HTTP status of a cloud error, if it has one"""
    status = error.args[0] if error.args else None
    return status if isinstance(status, int) else None


def _split(items: list[Any], count: int) -> list[list[Any]]:
    """Split items in count parts of about the same size"""
    size, rest = divmod(len(items), count)
    parts = []
    start = 0
    for index in range(count):
        end = start + size + (index < rest)
        parts.append(items[start:end])
        start = end
    return [part for part in parts if part]


class _DataItemParts:
    """Asks for data items in parts after a 500 for all of them"""

    def __init__(
        self,
        key: tuple[str, str],
        items: list[Any],
        count: int,
        error: ConnectionException | None,
        keep: bool = True,
    ) -> None:
        self.key = key
        self.keep = keep
        self.items = items
        self.first_error: ConnectionException | None = error
        self.queue = deque((part, count) for part in _split(items, count))
        self.sent = 0
        self.answers: list[dict[str, Any]] = []
        self.answered_items = 0
        self.answered_count = 0

    @staticmethod
    def saved_count(key: tuple[str, str]) -> int:
        """Get the part count to use now, 1 for the full request"""
        count, until = _data_item_parts.get(key, (1, 0.0))
        if until > time.monotonic():
            return count
        _data_item_parts.pop(key, None)
        return 1

    @staticmethod
    def full_failed(key: tuple[str, str]) -> bool:
        """Count a 500 for the full request, tell if the parts are kept"""
        _full_item_failures[key] = _full_item_failures.get(key, 0) + 1
        return _full_item_failures[key] >= _KEEP_PARTS_AFTER

    @staticmethod
    def full_answered(key: tuple[str, str]) -> None:
        """Forget the 500s of the full request"""
        _full_item_failures.pop(key, None)

    def next_part(self) -> tuple[list[Any], int] | None:
        """Get the next part to ask for, None when done"""
        if not self.queue or self.sent >= _MAX_PART_REQUESTS:
            return None
        self.sent += 1
        return self.queue.popleft()

    def add_answer(self, part: list[Any], count: int, answer: Any) -> None:
        """Keep the answer of a part"""
        self.answers.append(answer or {})
        self.answered_items += len(part)
        self.answered_count = max(self.answered_count, count)

    def add_error(
        self, part: list[Any], count: int, error: ConnectionException
    ) -> None:
        """Split a part that failed with 500, raise other errors"""
        if error_status(error) != 500:
            raise error
        if self.first_error is None:
            self.first_error = error
        if len(part) > 2:
            self.queue.extend((half, count * 2) for half in _split(part, 2))

    def result(self) -> dict[str, Any]:
        """Merge the answers, or raise the first error when none came"""
        if not self.answers:
            _data_item_parts.pop(self.key, None)
            raise self.first_error or ConnectionException(500)
        if self.keep:
            until = _data_item_parts.get(self.key, (0, 0.0))[1]
            if until <= time.monotonic():
                until = time.monotonic() + _PARTS_SECONDS
                _LOGGER.warning(
                    "Data items failed with 500, asking in %s parts for %s s",
                    self.answered_count,
                    _PARTS_SECONDS,
                )
            _data_item_parts[self.key] = (self.answered_count, until)
        if missing := len(self.items) - self.answered_items:
            _LOGGER.warning("%s of %s data items failed", missing, len(self.items))
        return {
            **self.answers[0],
            "items": [
                item for answer in self.answers for item in answer.get("items", [])
            ],
        }


def _data_items_body(
    items: list[Any], features: dict[str, Any], culture: str
) -> dict[str, Any]:
    """Build the body of a data items request"""
    return {
        "useCache": False,
        "items": items,
        "features": features,
        "culture": culture,
    }


class AristonAPI:
    """Ariston API class"""

    def __init__(
        self,
        username: str,
        password: str,
        api_url: str = ARISTON_API_URL,
        user_agent: str = ARISTON_USER_AGENT,
    ) -> None:
        """Constructor for Ariston API."""
        self.__username = username
        self.__password = password
        self.__api_url = api_url
        self.__token = ""
        self.__user_agent = user_agent
        self.__account = (api_url, username)
        url = urlsplit(api_url)
        self.__web_url = f"{url.scheme}://{url.netloc}/"

    def __check_blocked(self) -> None:
        """Raise while the cloud blocks our requests"""
        seconds_left = _blocked_until.get(self.__account, 0.0) - time.monotonic()
        if seconds_left > 0:
            raise ConnectionException(
                429, f"blocked locally for {math.ceil(seconds_left)} s"
            )

    def __block(self, content: str) -> None:
        """Stop requests for the time the cloud asks in a 429 answer"""
        if match := _BLOCKED_FOR.search(content):
            seconds = int(match.group(1))
            _LOGGER.debug("Cloud blocks requests for %s s", seconds)
        else:
            seconds = _DEFAULT_BLOCK_SECONDS
            _LOGGER.warning(
                "Unknown 429 answer, blocking requests for %s s: %s", seconds, content
            )
        # A later 429 must not shorten a longer block.
        _blocked_until[self.__account] = max(
            _blocked_until.get(self.__account, 0.0), time.monotonic() + seconds
        )

    def __raise_blocked(
        self, content: bytes, only_block_time: bool = False
    ) -> NoReturn:
        """Block the account after a 429 answer and raise"""
        text = content.decode(errors="replace")
        if only_block_time:
            # A web page can hold personal data: keep only the block time.
            match = _BLOCKED_FOR.search(text)
            text = match.group(0) if match else ""
        self.__block(text)
        raise ConnectionException(429, text)

    def connect(self) -> bool:
        """Login to ariston cloud and get token"""

        try:
            response = self._post(
                f"{self.__api_url}{ARISTON_LOGIN}",
                {"usr": self.__username, "pwd": self.__password},
            )

            if response is None:
                return False

            self.__token = response["token"]

            return True

        except Exception as error:
            raise ConnectionException() from error

    def get_detailed_devices(self) -> list[Any]:
        """Get detailed cloud devices"""
        devices = self._get(f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_PLANTS}")
        if devices is not None:
            return list(devices)
        return []

    def get_detailed_velis_devices(self) -> list[Any]:
        """Get detailed cloud devices"""
        devices = self._get(f"{self.__api_url}{ARISTON_VELIS}/{ARISTON_PLANTS}")
        if devices is not None:
            return list(devices)
        return []

    def get_devices(self) -> list[Any]:
        """Get cloud devices"""
        devices = self._get(
            f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_PLANTS}/{ARISTON_LITE}"
        )
        if devices is not None:
            return list(devices)
        return []

    def get_features_for_device(self, gw_id: str) -> dict[str, Any]:
        """Get features for the device"""
        features = self._get(
            f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_PLANTS}/{gw_id}/features"
        )
        if features is not None:
            return features
        return {}

    def get_energy_account(self, gw_id: str) -> dict[str, Any]:
        """Get energy account for the device"""
        energy_account = self._get(
            f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_REPORTS}/{gw_id}/energyAccount"
        )
        if energy_account is not None:
            return energy_account
        return {}

    def get_consumptions_sequences(self, gw_id: str, usages: str) -> list[Any]:
        """Get consumption sequences for the device"""
        consumptions_sequences = self._get(
            f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_REPORTS}/{gw_id}/consSequencesApi8?usages={usages}"
        )
        if consumptions_sequences is not None:
            return list(consumptions_sequences)
        return []

    def get_consumptions_settings(self, gw_id: str) -> dict[str, Any]:
        """Get consumption settings"""
        consumptions_settings = self._post(
            f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_PLANTS}/{gw_id}/getConsumptionsSettings",
            {},
        )
        if consumptions_settings is not None:
            return consumptions_settings
        return {}

    def set_consumptions_settings(
        self,
        gw_id: str,
        consumptions_settings: dict[str, Any],
    ) -> None:
        """Get consumption settings"""
        self._post(
            f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_PLANTS}/{gw_id}/consumptionsSettings",
            consumptions_settings,
        )

    @staticmethod
    def get_items(features: dict[str, Any]) -> list[dict[str, int]]:
        """Get the Final[str] strings from DeviceProperies and ThermostatProperties"""
        items: list[dict[str, Any]] = DeviceProperties.list(0)
        for zone in features[DeviceFeatures.ZONES]:
            items.extend(ThermostatProperties.list(zone[ZoneAttribute.NUM]))
        return items

    def get_properties(
        self, gw_id: str, features: dict[str, Any], culture: str, umsys: str
    ) -> dict[str, Any]:
        """Get device properties"""
        path = f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_DATA_ITEMS}/{gw_id}/get?umsys={umsys}"
        items = self.get_items(features)
        key = (self.__api_url, gw_id)
        count = _DataItemParts.saved_count(key)
        error = None
        keep = True
        if count == 1:
            try:
                properties = self._post(
                    path, _data_items_body(items, features, culture)
                )
            except ConnectionException as full_error:
                if error_status(full_error) != 500:
                    raise
                error = full_error
                count = 2
                keep = _DataItemParts.full_failed(key)
            else:
                _DataItemParts.full_answered(key)
                return properties or {}
        parts = _DataItemParts(key, items, count, error, keep)
        while next_part := parts.next_part():
            part, part_count = next_part
            try:
                answer = self.__request(
                    "POST",
                    path,
                    body=_data_items_body(part, features, culture),
                    retry_server_errors=False,
                )
            except ConnectionException as part_error:
                parts.add_error(part, part_count, part_error)
            else:
                parts.add_answer(part, part_count, answer)
        return parts.result()

    def get_bsb_plant_data(self, gw_id: str) -> dict[str, Any]:
        """Get BSB plant data."""
        data = self._get(
            f"{self.__api_url}{ARISTON_REMOTE}/{PlantData.Bsb.value}/{gw_id}"
        )
        if data is not None:
            return data
        return {}

    def get_velis_plant_data(self, plant_data: PlantData, gw_id: str) -> dict[str, Any]:
        """Get Velis properties"""
        data = self._get(f"{self.__api_url}{ARISTON_VELIS}/{plant_data.value}/{gw_id}")
        if data is not None:
            return data
        return {}

    def get_velis_plant_settings(
        self, plant_data: PlantData, gw_id: str
    ) -> dict[str, Any]:
        """Get Velis settings"""
        settings = self._get(
            f"{self.__api_url}{ARISTON_VELIS}/{plant_data.value}/{gw_id}/plantSettings"
        )
        if settings is not None:
            return settings
        return {}

    def __menu_items_url(self, gw_id: str, item_ids: Iterable[int] | None) -> str:
        """Return the menu items url, for the GALEVO items when item_ids is None"""
        ids = (
            MenuItemNames.values()
            if item_ids is None
            else ",".join(str(item_id) for item_id in item_ids)
        )
        return f"{self.__api_url}{ARISTON_MENU_ITEMS}/{gw_id}?menuItems={ids}"

    def get_menu_items(
        self, gw_id: str, item_ids: Iterable[int] | None = None
    ) -> list[dict[str, Any]]:
        """Get menu items"""
        items = self._get(self.__menu_items_url(gw_id, item_ids))
        if items is not None:
            return items
        return []

    def set_property(
        self,
        gw_id: str,
        zone_id: int,
        features: dict[str, Any],
        device_property: str,
        value: float,
        prev_value: float,
        umsys: str,
    ) -> None:
        """Set device properties"""
        self._post(
            f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_DATA_ITEMS}/{gw_id}/set?umsys={umsys}",
            {
                "items": [
                    {
                        "id": device_property,
                        "prevValue": prev_value,
                        "value": value,
                        "zone": zone_id,
                    }
                ],
                "features": features,
            },
        )

    def set_evo_number_of_showers(self, gw_id: str, number_of_showers: int) -> None:
        """Set Velis Evo number of showers"""
        self._post(
            f"{self.__api_url}{ARISTON_VELIS}/{PlantData.PD.value}/{gw_id}/showers",
            {
                "new": int(number_of_showers),
            },
        )

    def set_evo_mode(self, gw_id: str, value: WaterHeaterMode) -> None:
        """Set Velis Evo mode"""
        self._post(
            f"{self.__api_url}{ARISTON_VELIS}/{PlantData.Med.value}/{gw_id}/mode",
            {
                "new": value.value,
            },
        )

    def set_lydos_mode(self, gw_id: str, value: LydosPlantMode) -> None:
        """Set Velis Lydos mode"""
        self._post(
            f"{self.__api_url}{ARISTON_VELIS}/{PlantData.Se.value}/{gw_id}/mode",
            {
                "new": value.value,
            },
        )

    @staticmethod
    def _nuos_mode_body(
        value: NuosSplitOperativeMode, old_value: int | None
    ) -> dict[str, int]:
        """Get the body of a Nuos mode change"""
        # The cloud ignores GREEN without "old". If the old mode is unknown,
        # send another mode, as old == new may be ignored too.
        if old_value is None:
            old_value = 1 if value.value == 0 else 0
        return {"new": value.value, "old": old_value}

    def set_nuos_mode(
        self,
        gw_id: str,
        value: NuosSplitOperativeMode,
        old_value: int | None = None,
    ) -> None:
        """Set Velis Nuos mode"""
        self._post(
            f"{self.__api_url}{ARISTON_VELIS}/{PlantData.Slp.value}/{gw_id}/operativeMode",
            self._nuos_mode_body(value, old_value),
        )

    def set_bsb_mode(self, gw_id: str, value: BsbOperativeMode) -> None:
        """Set Bsb mode"""
        self._post(
            f"{self.__api_url}{ARISTON_REMOTE}/{PlantData.Bsb.value}/{gw_id}/dhwMode",
            {
                "new": value.value,
            },
        )

    def set_bsb_zone_mode(
        self,
        gw_id: str,
        zone: int,
        value: BsbZoneMode,
        old_value: BsbZoneMode,
        is_cooling: bool,
    ) -> None:
        """Set Bsb zone mode"""
        self._post(
            f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_BSB_ZONES}/{gw_id}/{zone}/mode?isCooling={is_cooling}",
            {"new": value.value, "old": old_value.value},
        )

    def set_evo_temperature(self, gw_id: str, value: float) -> None:
        """Set Velis Evo temperature"""
        self._post(
            f"{self.__api_url}{ARISTON_VELIS}/{PlantData.Med.value}/{gw_id}/temperature",
            {
                "new": value,
            },
        )

    def set_lydos_temperature(self, gw_id: str, value: float) -> None:
        """Set Velis Lydos temperature"""
        self._post(
            f"{self.__api_url}{ARISTON_VELIS}/{PlantData.Se.value}/{gw_id}/temperature",
            {
                "new": value,
            },
        )

    def set_nuos_temperature(
        self,
        gw_id: str,
        comfort: float,
        reduced: float,
        old_comfort: float | None,
        old_reduced: float | None,
    ) -> None:
        """Set Nuos temperature"""
        self._post(
            f"{self.__api_url}{ARISTON_VELIS}/{PlantData.Slp.value}/{gw_id}/temperatures",
            {
                "new": {
                    "comfort": comfort,
                    "reduced": reduced,
                },
                "old": {
                    "comfort": old_comfort,
                    "reduced": old_reduced,
                },
            },
        )

    def set_bsb_temperature(
        self,
        gw_id: str,
        comfort: float,
        reduced: float,
        old_comfort: float | None,
        old_reduced: float | None,
    ) -> None:
        """Set Bsb temperature"""
        self._post(
            f"{self.__api_url}{ARISTON_REMOTE}/{PlantData.Bsb.value}/{gw_id}/dhwTemp",
            {
                "new": {
                    "comf": comfort,
                    "econ": reduced,
                },
                "old": {
                    "comf": old_comfort,
                    "econ": old_reduced,
                },
            },
        )

    def set_bsb_zone_temperature(
        self,
        gw_id: str,
        zone: int,
        comfort: float,
        reduced: float,
        old_comfort: float | None,
        old_reduced: float | None,
        is_cooling: bool,
    ) -> None:
        """Set Bsb zone temperature"""
        self._post(
            f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_BSB_ZONES}/{gw_id}/{zone}/temperatures?isCooling={is_cooling}",
            {
                "new": {
                    "comf": comfort,
                    "econ": reduced,
                },
                "old": {
                    "comf": old_comfort,
                    "econ": old_reduced,
                },
            },
        )

    def set_nous_boost(self, gw_id: str, boost: bool) -> None:
        """ "Set Nous boost"""
        self._post(
            f"{self.__api_url}{ARISTON_VELIS}/{PlantData.Slp.value}/{gw_id}/boost",
            boost,
        )

    def set_evo_eco_mode(self, gw_id: str, eco_mode: bool) -> None:
        """Set Velis Evo eco mode"""
        self._post(
            f"{self.__api_url}{ARISTON_VELIS}/{PlantData.Med.value}/{gw_id}/switchEco",
            eco_mode,
        )

    def set_lux_power_option(self, gw_id: str, power_option: bool) -> None:
        """Set Velis Lux2 power option"""
        self._post(
            f"{self.__api_url}{ARISTON_VELIS}/{PlantData.Med.value}/{gw_id}/switchPowerOption",
            power_option,
        )

    def set_velis_power(self, plant_data: PlantData, gw_id: str, power: bool) -> None:
        """Set Velis power"""
        self._post(
            f"{self.__api_url}{ARISTON_VELIS}/{plant_data.value}/{gw_id}/switch",
            power,
        )

    def set_velis_plant_setting(
        self,
        plant_data: PlantData,
        gw_id: str,
        setting: str,
        value: float,
        old_value: float,
    ) -> None:
        """Set Velis plant setting"""
        self._post(
            f"{self.__api_url}{ARISTON_VELIS}/{plant_data.value}/{gw_id}/plantSettings",
            {setting: {"new": value, "old": old_value}},
        )

    def get_thermostat_time_progs(
        self, gw_id: str, zone: int, umsys: str
    ) -> dict[str, Any]:
        """Get thermostat time programs"""
        thermostat_time_progs = self._get(
            f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_TIME_PROGS}/{gw_id}/ChZn{zone}?umsys={umsys}",
        )
        if thermostat_time_progs is not None:
            return thermostat_time_progs
        return {}

    def set_holiday(
        self,
        gw_id: str,
        holiday_end_date: str | None,
    ) -> None:
        """Set holidays"""
        self._post(
            f"{self.__api_url}{ARISTON_REMOTE}/{PlantData.PD}/{gw_id}/holiday",
            {
                "new": holiday_end_date,
            },
        )

    def get_bus_errors(self, gw_id: str) -> list[Any]:
        """Get bus errors"""
        bus_errors = self._get(
            f"{self.__api_url}{ARISTON_BUS_ERRORS}?gatewayId={gw_id}&blockingOnly=False&culture=en-US"
        )
        if bus_errors is not None:
            return list(bus_errors)
        return []

    def get_metering_data(
        self, gw_id: str, features: dict[str, Any], has_cooling: bool | None
    ) -> dict[str, Any]:
        """Get the metering data of the web app, with heat produced"""
        with requests.Session() as session:
            session.headers["User-Agent"] = ARISTON_WEB_USER_AGENT
            self.__web_post(
                session, f"{self.__web_url}{ARISTON_WEB_LOGIN}", self.__web_login_body()
            )
            if ARISTON_WEB_COOKIE not in session.cookies:
                raise ConnectionException("Web login failed")
            content = self.__web_post(
                session,
                f"{self.__web_url}{ARISTON_WEB_METERING}/{gw_id}",
                {"features": features, "hasCooling": has_cooling},
                _AJAX_HEADERS,
            )
        return self.__metering_data(content)

    def __web_login_body(self) -> dict[str, Any]:
        """Login body of the web app"""
        return {
            "email": self.__username,
            "password": self.__password,
            "rememberMe": False,
            "language": "English_Us",
        }

    def __web_error(self, status: int, content: bytes) -> NoReturn:
        """Raise for a web app answer that is not ok"""
        if status == 429:
            self.__raise_blocked(content, only_block_time=True)
        raise ConnectionException(status)

    @staticmethod
    def __metering_data(content: bytes) -> dict[str, Any]:
        """Get the data of a metering answer"""
        try:
            answer = json.loads(content)
        except ValueError as error:
            # The web app gives its login page when the session is not valid.
            raise ConnectionException("Metering answer is not JSON") from error
        if not isinstance(answer, dict) or not answer.get("ok"):
            message = answer.get("message") if isinstance(answer, dict) else None
            raise ConnectionException("Metering failed", message)
        data = answer.get("data")
        return data if isinstance(data, dict) else {}

    def __web_post(
        self,
        session: requests.Session,
        url: str,
        body: Any,
        headers: dict[str, str] | None = None,
    ) -> bytes:
        """POST to the web app in a cookie session"""
        self.__check_blocked()
        # Never log the answers: web pages hold personal data.
        _LOGGER.debug("Web request POST %s", url)
        # The login answer sets the cookie; the page it redirects to is not needed.
        response = session.post(
            url, json=body, headers=headers, timeout=30, allow_redirects=False
        )
        if not response.ok:
            self.__web_error(response.status_code, response.content)
        return response.content

    def __request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: Any = None,
        is_retry: bool = False,
        retry_server_errors: bool = True,
    ) -> dict[str, Any] | None:
        """Request with requests"""
        self.__check_blocked()
        headers: dict[str, Any] = {
            "User-Agent": self.__user_agent,
            "ar.authToken": self.__token,
        }

        _LOGGER.debug(
            "Request method %s, path: %s, params: %s",
            method,
            path,
            params,
        )
        response = requests.request(
            method, path, params=params, json=body, headers=headers, timeout=30
        )
        if not response.ok:
            match response.status_code:
                case 405:
                    if not is_retry:
                        if self.connect():
                            return self.__request(method, path, params, body, True)
                        raise ConnectionException("Login failed (password changed?)")
                    raise ConnectionException("Invalid token")
                case 404:
                    return None
                case 429:
                    self.__raise_blocked(response.content)
                case status if (
                    (status == 408 or status >= 500)
                    and retry_server_errors
                    and not is_retry
                ):
                    time.sleep(5)
                    return self.__request(method, path, params, body, True)
                case _:
                    raise ConnectionException(response.status_code)

        if len(response.content) > 0:
            answer = response.json()
            _LOGGER.debug("Response %s", answer)
            return answer

        return None

    def _post(self, path: str, body: Any) -> Any:
        """POST request"""
        return self.__request("POST", path, None, body)

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """GET request"""
        return self.__request("GET", path, params, None)

    async def async_connect(self) -> bool:
        """Async login to ariston cloud and get token"""

        try:
            response = await self._async_post(
                f"{self.__api_url}{ARISTON_LOGIN}",
                {"usr": self.__username, "pwd": self.__password},
            )

            if response is None:
                return False

            self.__token = response["token"]

            return True

        except Exception as error:
            raise ConnectionException() from error

    async def async_get_detailed_devices(self) -> list[Any]:
        """Async get detailed cloud devices"""
        detailed_devices = await self._async_get(
            f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_PLANTS}"
        )
        if detailed_devices is not None:
            return list(detailed_devices)
        return []

    async def async_get_detailed_velis_devices(self) -> list[Any]:
        """Async get detailed cloud devices"""
        detailed_velis_devices = await self._async_get(
            f"{self.__api_url}{ARISTON_VELIS}/{ARISTON_PLANTS}"
        )
        if detailed_velis_devices is not None:
            return list(detailed_velis_devices)
        return []

    async def async_get_devices(self) -> list[Any]:
        """Async get cloud devices"""
        devices = await self._async_get(
            f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_PLANTS}/{ARISTON_LITE}"
        )
        if devices is not None:
            return list(devices)
        return []

    async def async_get_features_for_device(self, gw_id: str) -> dict[str, Any] | None:
        """Async get features for the device"""
        return await self._async_get(
            f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_PLANTS}/{gw_id}/features"
        )

    async def async_get_energy_account(self, gw_id: str) -> dict[str, Any]:
        """Async get energy account for the device"""
        energy_account = await self._async_get(
            f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_REPORTS}/{gw_id}/energyAccount"
        )
        if energy_account is not None:
            return energy_account
        return {}

    async def async_get_consumptions_sequences(
        self, gw_id: str, usages: str
    ) -> list[Any]:
        """Async get consumption sequences for the device"""
        consumptions_sequences = await self._async_get(
            f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_REPORTS}/{gw_id}/consSequencesApi8?usages={usages}"
        )
        if consumptions_sequences is not None:
            return list(consumptions_sequences)
        return []

    async def async_get_consumptions_settings(self, gw_id: str) -> dict[str, Any]:
        """Async get consumption settings"""
        consumptions_settings = await self._async_post(
            f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_PLANTS}/{gw_id}/getConsumptionsSettings",
            {},
        )
        if consumptions_settings is not None:
            return consumptions_settings
        return {}

    async def async_set_consumptions_settings(
        self,
        gw_id: str,
        consumptions_settings: dict[str, Any],
    ) -> None:
        """Async set consumption settings"""
        await self._async_post(
            f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_PLANTS}/{gw_id}/consumptionsSettings",
            consumptions_settings,
        )

    async def async_get_properties(
        self, gw_id: str, features: dict[str, Any], culture: str, umsys: str
    ) -> dict[str, Any]:
        """Async get device properties"""
        path = f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_DATA_ITEMS}/{gw_id}/get?umsys={umsys}"
        items = self.get_items(features)
        key = (self.__api_url, gw_id)
        count = _DataItemParts.saved_count(key)
        error = None
        keep = True
        if count == 1:
            try:
                properties = await self._async_post(
                    path, _data_items_body(items, features, culture)
                )
            except ConnectionException as full_error:
                if error_status(full_error) != 500:
                    raise
                error = full_error
                count = 2
                keep = _DataItemParts.full_failed(key)
            else:
                _DataItemParts.full_answered(key)
                return properties or {}
        parts = _DataItemParts(key, items, count, error, keep)
        while next_part := parts.next_part():
            part, part_count = next_part
            try:
                answer = await self.__async_request(
                    "POST",
                    path,
                    body=_data_items_body(part, features, culture),
                    retry_server_errors=False,
                )
            except ConnectionException as part_error:
                parts.add_error(part, part_count, part_error)
            else:
                parts.add_answer(part, part_count, answer)
        return parts.result()

    async def async_get_bsb_plant_data(self, gw_id: str) -> dict[str, Any]:
        """Get BSB plant data."""
        data = await self._async_get(
            f"{self.__api_url}{ARISTON_REMOTE}/{PlantData.Bsb.value}/{gw_id}"
        )
        if data is not None:
            return data
        return {}

    async def async_get_velis_plant_data(
        self, plant_data: PlantData, gw_id: str
    ) -> dict[str, Any]:
        """Async get Velis properties"""
        med_plant_data = await self._async_get(
            f"{self.__api_url}{ARISTON_VELIS}/{plant_data.value}/{gw_id}"
        )
        if med_plant_data is not None:
            return med_plant_data
        return {}

    async def async_get_velis_plant_settings(
        self, plant_data: PlantData, gw_id: str
    ) -> dict[str, Any]:
        """Async get Velis settings"""
        med_plant_settings = await self._async_get(
            f"{self.__api_url}{ARISTON_VELIS}/{plant_data.value}/{gw_id}/plantSettings"
        )
        if med_plant_settings is not None:
            return med_plant_settings
        return {}

    async def async_get_menu_items(
        self, gw_id: str, item_ids: Iterable[int] | None = None
    ) -> list[dict[str, Any]]:
        """Async get menu items"""
        items = await self._async_get(self.__menu_items_url(gw_id, item_ids))
        if items is not None:
            return items
        return []

    async def async_set_property(
        self,
        gw_id: str,
        zone_id: int,
        features: dict[str, Any],
        device_property: str,
        value: float,
        prev_value: float,
        umsys: str,
    ) -> None:
        """Async set device properties"""
        await self._async_post(
            f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_DATA_ITEMS}/{gw_id}/set?umsys={umsys}",
            {
                "items": [
                    {
                        "id": device_property,
                        "prevValue": prev_value,
                        "value": value,
                        "zone": zone_id,
                    }
                ],
                "features": features,
            },
        )

    async def async_set_evo_number_of_showers(
        self, gw_id: str, number_of_showers: int
    ) -> None:
        """Set Velis Evo number of showers"""
        await self._async_post(
            f"{self.__api_url}{ARISTON_VELIS}/{PlantData.PD.value}/{gw_id}/showers",
            {
                "new": int(number_of_showers),
            },
        )

    async def async_set_evo_mode(self, gw_id: str, value: WaterHeaterMode) -> None:
        """Async set Velis Evo mode"""
        await self._async_post(
            f"{self.__api_url}{ARISTON_VELIS}/{PlantData.Med.value}/{gw_id}/mode",
            {
                "new": value.value,
            },
        )

    async def async_set_lydos_mode(self, gw_id: str, value: LydosPlantMode) -> None:
        """Async set Velis Lydos mode"""
        await self._async_post(
            f"{self.__api_url}{ARISTON_VELIS}/{PlantData.Se.value}/{gw_id}/mode",
            {
                "new": value.value,
            },
        )

    async def async_set_nuos_mode(
        self,
        gw_id: str,
        value: NuosSplitOperativeMode,
        old_value: int | None = None,
    ) -> None:
        """Async set Velis Nuos mode"""
        await self._async_post(
            f"{self.__api_url}{ARISTON_VELIS}/{PlantData.Slp.value}/{gw_id}/operativeMode",
            self._nuos_mode_body(value, old_value),
        )

    async def async_set_bsb_mode(self, gw_id: str, value: BsbOperativeMode) -> None:
        """Async set Bsb mode"""
        await self._async_post(
            f"{self.__api_url}{ARISTON_REMOTE}/{PlantData.Bsb.value}/{gw_id}/dhwMode",
            {
                "new": value.value,
            },
        )

    async def async_set_bsb_zone_mode(
        self,
        gw_id: str,
        zone: int,
        value: BsbZoneMode,
        old_value: BsbZoneMode,
        is_cooling: bool,
    ) -> None:
        """Async set Bsb zone mode"""
        await self._async_post(
            f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_BSB_ZONES}/{gw_id}/{zone}/mode?isCooling={is_cooling}",
            {"new": value.value, "old": old_value.value},
        )

    async def async_set_evo_temperature(self, gw_id: str, value: float) -> None:
        """Async set Velis Evo temperature"""
        await self._async_post(
            f"{self.__api_url}{ARISTON_VELIS}/{PlantData.Med.value}/{gw_id}/temperature",
            {
                "new": value,
            },
        )

    async def async_set_lydos_temperature(self, gw_id: str, value: float) -> None:
        """Async set Velis Lydos temperature"""
        await self._async_post(
            f"{self.__api_url}{ARISTON_VELIS}/{PlantData.Se.value}/{gw_id}/temperature",
            {
                "new": value,
            },
        )

    async def async_set_nuos_temperature(
        self,
        gw_id: str,
        comfort: float,
        reduced: float,
        old_comfort: float | None,
        old_reduced: float | None,
    ) -> None:
        """Async set Velis Lydos temperature"""
        await self._async_post(
            f"{self.__api_url}{ARISTON_VELIS}/{PlantData.Slp.value}/{gw_id}/temperatures",
            {
                "new": {
                    "comfort": comfort,
                    "reduced": reduced,
                },
                "old": {
                    "comfort": old_comfort,
                    "reduced": old_reduced,
                },
            },
        )

    async def async_set_bsb_temperature(
        self,
        gw_id: str,
        comfort: float,
        reduced: float,
        old_comfort: float | None,
        old_reduced: float | None,
    ) -> None:
        """Async set Bsb temperature"""
        await self._async_post(
            f"{self.__api_url}{ARISTON_REMOTE}/{PlantData.Bsb.value}/{gw_id}/dhwTemp",
            {
                "new": {
                    "comf": comfort,
                    "econ": reduced,
                },
                "old": {
                    "comf": old_comfort,
                    "econ": old_reduced,
                },
            },
        )

    async def async_set_bsb_zone_temperature(
        self,
        gw_id: str,
        zone: int,
        comfort: float,
        reduced: float,
        old_comfort: float | None,
        old_reduced: float | None,
        is_cooling: bool,
    ) -> None:
        """Async set Bsb zone temperature"""
        await self._async_post(
            f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_BSB_ZONES}/{gw_id}/{zone}/temperatures?isCooling={is_cooling}",
            {
                "new": {
                    "comf": comfort,
                    "econ": reduced,
                },
                "old": {
                    "comf": old_comfort,
                    "econ": old_reduced,
                },
            },
        )

    async def async_set_nous_boost(self, gw_id: str, boost: bool) -> None:
        """ "Set Nous boost"""
        await self._async_post(
            f"{self.__api_url}{ARISTON_VELIS}/{PlantData.Slp.value}/{gw_id}/boost",
            boost,
        )

    async def async_set_evo_eco_mode(self, gw_id: str, eco_mode: bool) -> None:
        """Async set Velis Evo eco mode"""
        await self._async_post(
            f"{self.__api_url}{ARISTON_VELIS}/{PlantData.Med.value}/{gw_id}/switchEco",
            eco_mode,
        )

    async def async_set_lux_power_option(self, gw_id: str, power_option: bool) -> None:
        """Set Velis Lux2 power option"""
        await self._async_post(
            f"{self.__api_url}{ARISTON_VELIS}/{PlantData.Med.value}/{gw_id}/switchPowerOption",
            power_option,
        )

    async def async_set_velis_power(
        self, plant_data: PlantData, gw_id: str, power: bool
    ) -> None:
        """Async set Velis power"""
        await self._async_post(
            f"{self.__api_url}{ARISTON_VELIS}/{plant_data.value}/{gw_id}/switch",
            power,
        )

    async def async_set_velis_plant_setting(
        self,
        plant_data: PlantData,
        gw_id: str,
        setting: str,
        value: float,
        old_value: float,
    ) -> None:
        """Async set Velis Evo plant setting"""
        await self._async_post(
            f"{self.__api_url}{ARISTON_VELIS}/{plant_data.value}/{gw_id}/plantSettings",
            {setting: {"new": value, "old": old_value}},
        )

    async def async_get_thermostat_time_progs(
        self, gw_id: str, zone: int, umsys: str
    ) -> dict[str, Any] | None:
        """Async get thermostat time programs"""
        return await self._async_get(
            f"{self.__api_url}{ARISTON_REMOTE}/{ARISTON_TIME_PROGS}/{gw_id}/ChZn{zone}?umsys={umsys}",
        )

    async def async_set_holiday(
        self,
        gw_id: str,
        holiday_end_date: str | None,
    ) -> None:
        """Async set holidays"""

        await self._async_post(
            f"{self.__api_url}{ARISTON_REMOTE}/{PlantData.PD}/{gw_id}/holiday",
            {
                "new": holiday_end_date,
            },
        )

    async def async_get_bus_errors(self, gw_id: str) -> list[Any]:
        """Async get bus errors"""
        bus_errors = await self._async_get(
            f"{self.__api_url}{ARISTON_BUS_ERRORS}?gatewayId={gw_id}&blockingOnly=False&culture=en-US"
        )
        if bus_errors is not None:
            return list(bus_errors)
        return []

    async def async_get_metering_data(
        self, gw_id: str, features: dict[str, Any], has_cooling: bool | None
    ) -> dict[str, Any]:
        """Async get the metering data of the web app, with heat produced"""
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=30),
            headers={"User-Agent": ARISTON_WEB_USER_AGENT},
        ) as session:
            await self.__async_web_post(
                session, f"{self.__web_url}{ARISTON_WEB_LOGIN}", self.__web_login_body()
            )
            if not any(
                cookie.key == ARISTON_WEB_COOKIE for cookie in session.cookie_jar
            ):
                raise ConnectionException("Web login failed")
            content = await self.__async_web_post(
                session,
                f"{self.__web_url}{ARISTON_WEB_METERING}/{gw_id}",
                {"features": features, "hasCooling": has_cooling},
                _AJAX_HEADERS,
            )
        return self.__metering_data(content)

    async def __async_web_post(
        self,
        session: aiohttp.ClientSession,
        url: str,
        body: Any,
        headers: dict[str, str] | None = None,
    ) -> bytes:
        """Async POST to the web app in a cookie session"""
        self.__check_blocked()
        _LOGGER.debug("Web request POST %s", url)
        async with session.post(
            url, json=body, headers=headers, allow_redirects=False
        ) as response:
            content = await response.read()
        if not response.ok:
            self.__web_error(response.status, content)
        return content

    async def __async_request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: Any = None,
        is_retry: bool = False,
        retry_server_errors: bool = True,
    ) -> dict[str, Any] | None:
        """Async request with aiohttp"""
        self.__check_blocked()
        headers: dict[str, Any] = {
            "User-Agent": self.__user_agent,
            "ar.authToken": self.__token,
        }

        _LOGGER.debug(
            "Request method %s, path: %s, params: %s",
            method,
            path,
            params,
        )

        # Apply an explicit total timeout so a stalled request fails fast
        # instead of relying on aiohttp's 5 minute default. This mirrors the
        # 30 second timeout used by the synchronous `requests` path.
        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            response = await session.request(
                method, path, params=params, json=body, headers=headers
            )

            if not response.ok:
                match response.status:
                    case 405:
                        if not is_retry:
                            if await self.async_connect():
                                return await self.__async_request(
                                    method, path, params, body, True
                                )
                            raise ConnectionException(
                                "Login failed (password changed?)"
                            )
                        raise ConnectionException("Invalid token")
                    case 404:
                        return None
                    case 429:
                        self.__raise_blocked(await response.content.read())
                    case status if (
                        (status == 408 or status >= 500)
                        and retry_server_errors
                        and not is_retry
                    ):
                        await asyncio.sleep(5)
                        return await self.__async_request(
                            method, path, params, body, True
                        )
                    case _:
                        raise ConnectionException(response.status)

            if response.content_length and response.content_length > 0:
                answer = await response.json()
                _LOGGER.debug("Response %s", answer)
                return answer

            return None

    async def _async_post(self, path: str, body: Any) -> Any:
        """Async POST request"""
        return await self.__async_request("POST", path, None, body)

    async def _async_get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """Async GET request"""
        return await self.__async_request("GET", path, params, None)
