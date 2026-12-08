"""Tests for the Nuos Split device."""

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from ariston_net_api.ariston_api import AristonAPI
from ariston_net_api.const import (
    DeviceAttribute,
    NuosSplitHpState,
    NuosSplitOperativeMode,
    NuosSplitPlantMode,
    PlantData,
)
from ariston_net_api.nuos_split_device import AristonNuosSplitDevice

GATEWAY = "GW0000000001"


@pytest.fixture(params=[False, True], ids=["sync", "async"])
def is_async(request: pytest.FixtureRequest) -> bool:
    """Run the test with the sync and the async methods."""
    return request.param


async def call(target: Any, name: str, is_async: bool, *args: Any) -> None:
    """Call the sync or the async version of a method."""
    if is_async:
        await getattr(target, f"async_{name}")(*args)
    else:
        getattr(target, name)(*args)


def api_method(api: MagicMock, name: str, is_async: bool) -> MagicMock:
    """Return the fake API method that the sync or async code calls."""
    return getattr(api, f"async_{name}" if is_async else name)


def make_device(api: MagicMock, data: dict[str, Any]) -> AristonNuosSplitDevice:
    """Return a Nuos Split device whose cloud state is data, not loaded yet."""
    api.get_velis_plant_data.return_value = data
    api.async_get_velis_plant_data.return_value = data
    return AristonNuosSplitDevice(api, {DeviceAttribute.GW: GATEWAY})


async def test_green_plus_mode_text(api: MagicMock) -> None:
    """Green+ (opMode 6) has a mode text."""
    device = make_device(api, {"opMode": 6})
    await device.async_update_state()

    assert device.water_heater_current_mode_text == "GREEN_PLUS"
    assert "GREEN_PLUS" in device.water_heater_mode_operation_texts


@pytest.mark.parametrize(
    ("mode", "old_value", "old"),
    [
        (NuosSplitOperativeMode.GREEN, None, 1),
        (NuosSplitOperativeMode.FAST, None, 0),
        (NuosSplitOperativeMode.FAST, 0, 0),
        (NuosSplitOperativeMode.GREEN, 3, 3),
    ],
)
async def test_set_nuos_mode_sends_old(
    is_async: bool, mode: NuosSplitOperativeMode, old_value: int | None, old: int
) -> None:
    """The body always has "old"; an unknown one differs from the new mode."""
    api = AristonAPI("user", "password")
    with patch.object(api, "_post") as post, patch.object(api, "_async_post") as apost:
        await call(api, "set_nuos_mode", is_async, GATEWAY, mode, old_value)

    path, body = (apost if is_async else post).call_args.args
    assert path.endswith(f"/velis/slpPlantData/{GATEWAY}/operativeMode")
    assert body == {"new": mode.value, "old": old}


@pytest.mark.parametrize("loaded", [True, False], ids=["loaded", "not_loaded"])
async def test_set_operation_mode(api: MagicMock, is_async: bool, loaded: bool) -> None:
    """The new mode is sent with the old one and read back at once."""
    device = make_device(api, {"opMode": 2, "mode": 1})
    if loaded:
        await device.async_update_state()

    await call(device, "set_water_heater_operation_mode", is_async, "GREEN")

    api_method(api, "set_nuos_mode", is_async).assert_called_once_with(
        GATEWAY, NuosSplitOperativeMode.GREEN, 2
    )
    assert device.water_heater_mode_value == 0
    assert device.water_heater_current_mode_text == "GREEN"
    assert device.data["mode"] == 1


@pytest.mark.parametrize("loaded", [True, False], ids=["loaded", "no_reduced"])
async def test_set_temperature(api: MagicMock, is_async: bool, loaded: bool) -> None:
    """The reduced setpoint, loaded when unknown, is kept; comfort reads back."""
    device = make_device(api, {"comfortTemp": 50, "reducedTemp": 40})
    if loaded:
        await device.async_update_state()
    else:
        device.data = {"on": True}

    await call(device, "set_water_heater_temperature", is_async, 55)

    api_method(api, "set_nuos_temperature", is_async).assert_called_once_with(
        GATEWAY, 55, 40, 50, 40
    )
    assert device.water_heater_target_temperature == 55
    assert device.water_heater_reduced_temperature == 40


@pytest.mark.parametrize("cached", [{}, {"on": True}], ids=["empty", "no_comfort"])
async def test_set_reduced_temperature_keeps_comfort(
    api: MagicMock, is_async: bool, cached: dict[str, Any]
) -> None:
    """The comfort setpoint, loaded when unknown, is sent as comfort."""
    device = make_device(api, {"comfortTemp": 50, "reducedTemp": 40, "waterTemp": 35})
    device.data = dict(cached)

    await call(device, "set_water_heater_reduced_temperature", is_async, 42)

    api_method(api, "get_velis_plant_data", is_async).assert_called_once_with(
        PlantData.Slp, GATEWAY
    )
    api_method(api, "set_nuos_temperature", is_async).assert_called_once_with(
        GATEWAY, 50, 42, 50, 40
    )
    assert device.water_heater_target_temperature == 50
    assert device.water_heater_reduced_temperature == 42


async def test_set_temperature_without_reduced(api: MagicMock, is_async: bool) -> None:
    """An unknown reduced setpoint raises and sends nothing."""
    device = make_device(api, {"comfortTemp": 50, "waterTemp": 35})

    with pytest.raises(ValueError):
        await call(device, "set_water_heater_temperature", is_async, 55)

    api_method(api, "get_velis_plant_data", is_async).assert_called_once()
    api_method(api, "set_nuos_temperature", is_async).assert_not_called()


async def test_set_reduced_temperature_without_comfort(
    api: MagicMock, is_async: bool
) -> None:
    """An unknown comfort setpoint raises and sends nothing."""
    device = make_device(api, {"reducedTemp": 40, "waterTemp": 35})

    with pytest.raises(ValueError):
        await call(device, "set_water_heater_reduced_temperature", is_async, 42)

    api_method(api, "get_velis_plant_data", is_async).assert_called_once()
    api_method(api, "set_nuos_temperature", is_async).assert_not_called()


def test_hp_state_values() -> None:
    """The codes are the ones of the Ariston web app."""
    assert {state.name: state.value for state in NuosSplitHpState} == {
        "LOCKOUT": 0,
        "IDLE": 1,
        "HEATING": 2,
        "ANTILEGIONELLA": 3,
        "ANTIFREEZE": 4,
    }


@pytest.mark.parametrize("state", list(NuosSplitHpState), ids=lambda s: s.name)
async def test_hp_state(
    api: MagicMock, is_async: bool, state: NuosSplitHpState
) -> None:
    """A known code gives its value, its name and the cycle flag."""
    device = make_device(api, {"hpState": state.value})

    await call(device, "update_state", is_async)

    assert device.hp_state_value == state.value
    assert device.hp_state_text == state.name
    assert device.is_antileg is (state is NuosSplitHpState.ANTILEGIONELLA)


@pytest.mark.parametrize(
    ("data", "value"),
    [({}, None), ({"hpState": None}, None), ({"hpState": 99}, 99)],
    ids=["missing", "null", "unknown"],
)
async def test_hp_state_not_known(
    api: MagicMock, is_async: bool, data: dict[str, Any], value: int | None
) -> None:
    """A missing, null or unknown code gives no name and no cycle flag."""
    device = make_device(api, data)

    await call(device, "update_state", is_async)

    assert device.hp_state_value == value
    assert device.hp_state_text is None
    assert device.is_antileg is None


def test_hp_state_texts(api: MagicMock) -> None:
    """All names are listed in code order."""
    device = make_device(api, {})

    assert device.hp_state_texts == [
        "LOCKOUT",
        "IDLE",
        "HEATING",
        "ANTILEGIONELLA",
        "ANTIFREEZE",
    ]


def test_plant_mode_values() -> None:
    """The codes are the ones of the Ariston web app (eSlpPlantMode)."""
    assert NuosSplitPlantMode(1) is NuosSplitPlantMode.PROGRAM
    assert NuosSplitPlantMode(2) is NuosSplitPlantMode.MANUAL


# Menu item 358 as a Nuos Plus S2 sent it.
POWER_ITEM = {
    "id": 358,
    "nodeId": "T_18.5.0",
    "value": 500.0,
    "min": 0.0,
    "max": 65535.0,
    "unit": "",
    "error": False,
}


async def test_menu_items_are_a_separate_read(api: MagicMock, is_async: bool) -> None:
    """Only update_menu_items asks for the power consumption item."""
    api_method(api, "get_menu_items", is_async).return_value = [POWER_ITEM]
    device = make_device(api, {})

    await call(device, "update_state", is_async)
    api_method(api, "get_menu_items", is_async).assert_not_called()
    assert device.power_consumption_value is None

    await call(device, "update_menu_items", is_async)
    api_method(api, "get_menu_items", is_async).assert_called_once_with(GATEWAY, [358])
    assert device.power_consumption_value == 500.0


@pytest.mark.parametrize(
    ("items", "value"),
    [
        ([POWER_ITEM | {"value": 0.0}], 0.0),
        ([POWER_ITEM | {"value": 1800.0}], 1800.0),
        ([POWER_ITEM | {"error": True}], None),
        ([POWER_ITEM | {"value": None}], None),
        ([POWER_ITEM | {"id": 192}], None),
        ([], None),
    ],
    ids=["idle", "boost", "error", "no_value", "other_item", "no_items"],
)
async def test_power_consumption_value(
    api: MagicMock, items: list[dict[str, Any]], value: float | None
) -> None:
    """The value is None when the cloud has no good one."""
    api.async_get_menu_items.return_value = items
    device = make_device(api, {})

    await device.async_update_menu_items()

    assert device.power_consumption_value == value
