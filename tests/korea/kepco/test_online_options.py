"""KEPCO:ON 계정 옵션과 지정 고객번호 매칭 테스트 (합성 번호만 사용)."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from curl_cffi import AsyncSession

from custom_components.korea_incubator.config_flow import KoreaOptionsFlow
from custom_components.korea_incubator.kepco.const import kepco_online_credentials
from custom_components.korea_incubator.kepco.device import KepcoDevice
from custom_components.korea_incubator.kepco.exceptions import (
    KepcoCustomerMismatchError,
)
from custom_components.korea_incubator.kepco.online import KepcoOnlineClient
from custom_components.korea_incubator.sensor import KepcoHourlySensor

A = "1111114372"
OTHER = "3333330000"
B = "2222224381"


def online_client(custno, rows):
    client = KepcoOnlineClient(MagicMock(), "user", "pw", custno=custno)
    client._logged_in = True
    client._post_search = AsyncMock(return_value={"dlt_myPageAppendList": rows})
    return client


def row(si, cust=""):
    return {"SI_CUST_NO": si, "CUST_NO": cust}


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([row(OTHER), row(A)], A),
        ([row(OTHER), row("9000000001", A)], "9000000001"),
    ],
)
async def test_target_customer_row_is_selected(rows, expected):
    client = online_client(A, rows)
    await client._ensure_customer()
    assert client._cust_no == expected


@pytest.mark.parametrize("rows", [[row(OTHER), row(A)], [row("1", B), row("2", B)]])
async def test_missing_or_ambiguous_customer_never_falls_back(rows):
    client = online_client(B, rows)
    with pytest.raises(KepcoCustomerMismatchError) as raised:
        await client.async_get_power_planner()
    assert B not in str(raised.value)
    assert client._cust_no == ""
    # 고객 목록 조회 외에는 어떤 고객번호도 조회하지 않는다.
    assert client._post_search.await_count == 1


async def test_without_target_the_first_row_is_used():
    client = online_client(None, [row(OTHER), row(A)])
    await client._ensure_customer()
    assert client._cust_no == OTHER


def test_online_credentials_fall_back_per_field():
    assert kepco_online_credentials({}, "u", "p") == ("u", "p")
    assert kepco_online_credentials({"online_username": " "}, "u", "p") == ("u", "p")
    options = {"online_username": "on", "online_password": "secret"}
    assert kepco_online_credentials(options, "u", "p") == ("on", "secret")


def make_device(username=A, custno=None, options=None):
    return KepcoDevice(
        MagicMock(),
        "entry",
        username,
        "pw",
        MagicMock(spec=AsyncSession),
        custno=custno,
        options=options,
    )


def test_online_target_customer():
    assert make_device().online_target_custno == A
    assert make_device(custno=B).online_target_custno == B
    assert make_device(username="someone").online_target_custno is None


async def test_changing_online_credentials_resets_online_state():
    device = make_device(custno=B)
    old = device.online_client = MagicMock()
    device._online_usage = {"SESS_CNTR_KND_NM": "x"}
    device._account_fetched_at = device._preview_fetched_at = MagicMock()
    device.data = {"usage_info": {"SESS_CNTR_KND_NM": "x"}, "power_planner": {}}
    device._online_fields = {"SESS_CNTR_KND_NM"}

    assert await device.async_set_online_options({}) is False
    assert device.online_client is old

    options = {"online_username": "on", "online_password": "secret"}
    assert await device.async_set_online_options(options) is True
    assert device.online_credentials == ("on", "secret")
    assert device.online_client is None
    assert device._online_usage == {}
    assert device._account_fetched_at is None
    assert device._preview_fetched_at is None
    assert device.data == {"usage_info": {}}


def test_hourly_sensor_unavailable_while_legacy_is_down():
    coordinator = MagicMock(last_update_success=True, data={})
    device = MagicMock(available=True, legacy_available=False, unique_id="kepco_x")
    sensor = KepcoHourlySensor(coordinator, device, "usage", "n")
    assert sensor.available is False
    device.legacy_available = True
    assert sensor.available is True


def options_flow(current):
    entry = MagicMock(data={"service": "kepco"}, options=current)
    flow = KoreaOptionsFlow(entry)
    flow._config_entry = entry
    return flow


async def test_options_flow_saves_and_clears_online_account():
    current = {"online_username": "on", "online_password": "secret"}
    kept = await options_flow(current).async_step_kepco_options(
        {"scan_interval_minutes": 5, **current}
    )
    assert kept["data"]["online_username"] == "on"
    cleared = await options_flow(current).async_step_kepco_options(
        {"scan_interval_minutes": 5}
    )
    assert "online_username" not in cleared["data"]
    assert "online_password" not in cleared["data"]
