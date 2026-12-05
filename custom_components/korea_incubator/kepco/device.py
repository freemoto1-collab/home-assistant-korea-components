import asyncio
import time
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

import aiohttp
from curl_cffi import AsyncSession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import UpdateFailed

from ..const import DOMAIN, LOGGER
from ..utils import TZ_ASIA_SEOUL, parse_date_value
from .api import KST, KepcoApiClient, mask_custno
from .const import kepco_online_credentials
from .exceptions import KepcoApiError, KepcoAuthError, KepcoCustomerMismatchError
from .online import HOST as ONLINE_HOST
from .online import KepcoOnlineClient
from .online_account import (
    build_online_preview_info,
    build_online_usage_info,
    parse_meter_read_at,
)
from .power_planner import (
    DEFAULT_POWER_PLANNER_MAX_AGE,
    PowerPlannerReading,
    parse_power_planner_payload,
)
from .statistics import async_import_hourly, summarize_hourly

# Account data (customer, last bill) changes monthly; the bill preview follows
# the live meter, so it is refreshed more often.
ONLINE_ACCOUNT_TTL = timedelta(hours=6)
ONLINE_PREVIEW_TTL = timedelta(minutes=30)
# Use the meter's own reading time for the powerPlanner sample only when it is
# plausibly the same sample: not after the fetch and not hours older.
METER_TIME_MAX_LAG = timedelta(hours=3)


HOURLY_SYNC_INTERVAL = 1800  # 초
HOURLY_DAYS_INITIAL = 14
HOURLY_DAYS_REFRESH = 3


_ACCOUNT_LOCKS: dict[str, asyncio.Lock] = {}


def _account_lock(username: str) -> asyncio.Lock:
    """같은 아이디의 항목들은 서버 세션 상태(고객번호 선택)를 공유할 수 있어 직렬화한다."""
    lock = _ACCOUNT_LOCKS.get(username)
    if lock is None:
        lock = _ACCOUNT_LOCKS[username] = asyncio.Lock()
    return lock


def kepco_unique_id(username: str, custno: str | None = None) -> str:
    """기존 항목은 kepco_<아이디> 그대로, 로그인 아이디와 다른 고객번호만 접미사."""
    if custno and str(custno) != str(username):
        return f"kepco_{username}_{custno}"
    return f"kepco_{username}"


def kepco_display_name(
    username: str, custno: str | None = None, multiple: bool = False
) -> str:
    """표시 이름: 고객번호가 여러 개일 때만 뒤 4자리로 구분한다."""
    if multiple:
        return f"한전 ({mask_custno(custno or username)})"
    return "한전"


class KepcoDevice:
    def __init__(
        self,
        hass,
        entry_id: str,
        username: str,
        password: str,
        session: aiohttp.ClientSession | AsyncSession,
        custno: str | None = None,
        has_export: bool = False,
        options: Mapping[str, Any] | None = None,
    ):
        self.hass = hass
        self.entry_id = entry_id
        self.username = username
        self.password = password
        self.session = session
        self.api_client = KepcoApiClient(self.session)
        self.api_client.set_credentials(
            username, password
        )  # Set credentials for re-auth

        # 잉여(역송) 설비가 있는 고객번호인지. 한 번 True가 되면 유지(저장은 호출 측).
        self.has_export = bool(has_export)
        self.on_export_detected = None
        self.custno = str(custno) if custno else None
        self.api_client.set_customer(self.custno)
        self._customer_count: int | None = None
        self._customer_checked: float | None = None
        self._last_hourly_sync: float | None = None
        # 고객번호 목록을 확인하기 전(구 서비스 장애 중)에 이름을 가릴지 여부.
        self.multiple_hint = False
        # 고유 ID/통계 ID는 기존 값을 유지한다(기본 고객번호는 접미사 없음).
        self._unique_id = kepco_unique_id(username, self.custno)
        self.online_credentials = kepco_online_credentials(options, username, password)
        self._online_lock = asyncio.Lock()
        self._legacy_available = False
        self.data = {}  # 초기화 추가
        self._name = self.display_name
        self.online_client: KepcoOnlineClient | None = None
        self.last_power_planner: PowerPlannerReading | None = None
        self._online_usage: dict[str, Any] = {}
        self._account_fetched_at: datetime | None = None
        self._preview_usage: dict[str, Any] = {}
        self._preview_fetched_at: datetime | None = None
        self._meter_read_at: datetime | None = None
        self._online_fields: set[str] = set()
        # True: poll online.kepco.co.kr every update; False: only when legacy fails.
        self.online_realtime = True

    @property
    def display_name(self) -> str:
        if self._customer_count is None:
            multiple = self.custno is not None or self.multiple_hint
        else:
            multiple = self.custno is not None or self._customer_count > 1
        # 고객번호가 선택 저장된 항목은 이미 다중 고객 계정이다.
        current = self.custno or (self.data.get("usage_info") or {}).get("SESS_CUSTNO")
        return kepco_display_name(self.username, current, multiple)

    @property
    def unique_id(self) -> str:
        return self._unique_id

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._unique_id)},
            name=self.display_name,
            manufacturer="한국전력공사",
            model="KEPCO",
            configuration_url="https://pp.kepco.co.kr",
        )

    @property
    def legacy_available(self) -> bool:
        """True while pp.kepco.co.kr (the only hourly source) answers."""
        return self._legacy_available

    @property
    def online_target_custno(self) -> str | None:
        """Customer number KEPCO:ON must answer for (None: not known)."""
        if self.custno:
            return self.custno
        username = str(self.username or "")
        return username if username.isdigit() else None

    @property
    def available(self) -> bool:
        return self._legacy_available or not self.is_power_planner_stale()

    async def async_update(self):
        """Fetch legacy and online KEPCO data; either side may cover for the other."""
        # Legacy (hourly aggregates) and online (fresher powerPlanner) are
        # independent hosts: fetch them concurrently so one slow side does not
        # add to the other. The online side never raises.
        if self.online_realtime:
            legacy, _ = await asyncio.gather(
                self._fetch_legacy(),
                self._try_online_power_planner(),
                return_exceptions=True,
            )
        else:
            (legacy,) = await asyncio.gather(
                self._fetch_legacy(), return_exceptions=True
            )
            if isinstance(legacy, BaseException):
                await self._try_online_power_planner()
        if isinstance(legacy, BaseException):
            # Online ran while the previous legacy state still said "up": redo
            # the merge now that legacy is known to be down so it overrides.
            self._legacy_available = False
            self._merge_online_account()
        try:
            if isinstance(legacy, BaseException):
                raise legacy
            recent_usage, usage_info = legacy
            if self.last_power_planner is not None:
                recent_usage = self._select_recent_usage(
                    recent_usage, self.last_power_planner
                )
            kept = {
                key: self.data[key]
                for key in ("power_planner", "hourly")
                if isinstance(self.data.get(key), dict)
            }
            self.data = {
                "recent_usage": recent_usage,
                "usage_info": usage_info,
                **kept,
            }
            self._legacy_available = True
            self._online_fields.clear()
            self._merge_online_account()
            self._last_update_success = datetime.now()
            LOGGER.debug("KEPCO data updated successfully")
        except KepcoAuthError as err:
            self._legacy_available = False
            if self.is_power_planner_stale():
                LOGGER.error(f"Authentication error updating KEPCO data: {err}")
                raise UpdateFailed(f"Authentication error: {err}") from err
            LOGGER.warning(f"KEPCO auth error; using cached powerPlanner data: {err}")
        except KepcoApiError as err:
            self._legacy_available = False
            if self.is_power_planner_stale():
                LOGGER.warning(f"KEPCO API error updating data: {err}")
                raise UpdateFailed(f"KEPCO API error: {err}") from err
            LOGGER.warning(f"KEPCO API error; using cached powerPlanner data: {err}")
        except Exception as err:
            self._legacy_available = False
            # Keep the traceback reachable: this branch can hide parser bugs.
            LOGGER.debug("Unexpected KEPCO legacy update error", exc_info=True)
            if self.is_power_planner_stale():
                LOGGER.error("Error updating KEPCO data (%s)", type(err).__name__)
                raise UpdateFailed("Error communicating with KEPCO API") from None
            LOGGER.warning("KEPCO communication error; using cached powerPlanner data")

    async def _fetch_legacy(self) -> tuple[dict, dict]:
        async with _account_lock(self.username):
            await self._async_refresh_customer_count()
            recent_usage = await self.api_client.async_get_recent_usage()
            usage_info = await self.api_client.async_get_usage_info()
            self._mark_export(usage_info=usage_info)
            await self.async_sync_hourly_statistics()
        return recent_usage, usage_info

    def _mark_export(self, usage_info=None, points=None) -> None:
        """잉여 보유 판단: 발전설비 구분(SESS_GENT_INST_CLCD)이 있거나 잉여량>0 이력."""
        if self.has_export:
            return
        found = bool(
            isinstance(usage_info, dict) and usage_info.get("SESS_GENT_INST_CLCD")
        )
        found = found or any((p.get("export") or 0) > 0 for p in points or [])
        if not found:
            return
        self.has_export = True
        if callable(self.on_export_detected):
            self.on_export_detected()

    async def _async_refresh_customer_count(self) -> None:
        """계정의 고객번호 수를 한 번(이후 1시간마다) 확인해 표시 이름에 반영한다."""
        now = time.monotonic()
        if (
            self._customer_count is not None
            and self._customer_checked is not None
            and now - self._customer_checked < 3600
        ):
            return
        try:
            customers = await self.api_client.async_get_customers()
            if isinstance(customers, list):
                self._customer_count = len(customers)
                self._customer_checked = now
                # 고객번호를 따로 저장하지 않은 항목(기존 항목)은 로그인 아이디와 같은
                # 고객번호를 자기 번호로 고정해, 다른 항목의 전환에 휩쓸리지 않게 한다.
                if (
                    self.custno is None
                    and len(customers) > 1
                    and any(c.get("custno") == self.username for c in customers)
                ):
                    self.api_client.set_customer(self.username)
        except KepcoAuthError:
            raise
        except Exception as err:
            LOGGER.debug(f"KEPCO customer list check failed: {err}")

    async def async_sync_hourly_statistics(self, force: bool = False) -> None:
        """시간별 사용량/잉여량을 해당 시각 통계로 기록(최근 며칠 재조회로 백필).

        센서용 최근 시간 값은 매 폴링마다 오늘 데이터로 갱신한다.
        실패해도 기존 센서 갱신에는 영향을 주지 않는다.
        """
        now = time.monotonic()
        due = (
            force
            or self._last_hourly_sync is None
            or now - self._last_hourly_sync >= HOURLY_SYNC_INTERVAL
        )
        try:
            today = datetime.now(KST).date()
            if due:
                days = (
                    HOURLY_DAYS_REFRESH
                    if self._last_hourly_sync
                    else HOURLY_DAYS_INITIAL
                )
                points = []
                for offset in range(days - 1, -1, -1):
                    points.extend(
                        await self.api_client.async_get_hourly(
                            today - timedelta(days=offset)
                        )
                    )
                today_points = [p for p in points if p["start"].date() == today]
                self._mark_export(points=points)
                self.data["hourly"] = summarize_hourly(today_points)
                await async_import_hourly(
                    self.hass,
                    self._unique_id,
                    self.display_name,
                    points,
                    kinds=("usage", "export") if self.has_export else ("usage",),
                )
                self._last_hourly_sync = now
            else:
                today_points = await self.api_client.async_get_hourly(today)
                self._mark_export(points=today_points)
            self.data["hourly"] = summarize_hourly(today_points)
        except KepcoAuthError:
            raise
        except Exception as err:
            LOGGER.warning(f"KEPCO hourly statistics sync failed: {err}")

    async def async_refresh_online(self) -> bool:
        """Refresh from online.kepco.co.kr only; True when fresh data is held."""
        await self._try_online_power_planner()
        return not self.is_power_planner_stale()

    async def _try_online_power_planner(self) -> None:
        """Best-effort online.kepco.co.kr powerPlanner fallback."""
        async with self._online_lock:
            await self._run_online_refresh()

    async def async_set_online_options(self, options: Mapping[str, Any]) -> bool:
        """Apply the KEPCO:ON credentials; True when they changed.

        Waits for a running online refresh so that it cannot repopulate the
        caches with the previous account's answers.
        """
        credentials = kepco_online_credentials(options, self.username, self.password)
        async with self._online_lock:
            if credentials == self.online_credentials:
                return False
            self.online_credentials = credentials
            self._reset_online_state()
        return True

    def _reset_online_state(self) -> None:
        """Drop the online client, its cookies and everything it supplied."""
        self.online_client = None
        jar = getattr(getattr(self.session, "cookies", None), "jar", None)
        if jar is not None:
            for cookie in list(jar):
                if (cookie.domain or "").lstrip(".") == ONLINE_HOST:
                    jar.clear(cookie.domain, cookie.path, cookie.name)
        usage = self.data.get("usage_info")
        if isinstance(usage, dict):
            for target in (usage, usage.get("result")):
                if isinstance(target, dict):
                    for key in self._online_fields:
                        target.pop(key, None)
        self._online_fields.clear()
        self.last_power_planner = None
        self._online_usage = {}
        self._account_fetched_at = None
        self._preview_usage = {}
        self._preview_fetched_at = None
        self._meter_read_at = None
        self.data.pop("power_planner", None)

    async def _run_online_refresh(self) -> None:
        if self.online_client is None:
            self.online_client = KepcoOnlineClient(
                self.session,
                *self.online_credentials,
                custno=self.online_target_custno,
            )
        if self.online_client.login_rejected:
            LOGGER.debug("KEPCO online fallback skipped: credentials were rejected")
            return
        try:
            if (
                not self.online_client.logged_in
                and not await self.online_client.async_login()
            ):
                LOGGER.warning("KEPCO online login failed; no fallback")
                return
            try:
                payload = await self.online_client.async_get_power_planner()
                self.ingest_power_planner(payload)
                LOGGER.info("KEPCO online powerPlanner refreshed")
            except KepcoCustomerMismatchError as err:
                # The message carries a masked number only. Nothing else may be
                # queried for another customer.
                LOGGER.warning("%s", err)
                return
            except Exception as err:
                LOGGER.warning(
                    "KEPCO online powerPlanner failed (%s)", type(err).__name__
                )
            await self._refresh_online_account()
            meter = await self._refresh_online_preview()
            await self._refresh_meter_time(meter)
        except KepcoAuthError as err:
            LOGGER.warning("KEPCO online fallback auth/WAF error: %s", err)
        except KepcoApiError as err:
            LOGGER.warning("KEPCO online fallback error: %s", err)
        except Exception as err:
            LOGGER.warning("KEPCO online fallback failed (%s)", type(err).__name__)
            LOGGER.debug("KEPCO online fallback traceback", exc_info=True)
        finally:
            self._merge_online_account()

    @staticmethod
    def _is_fresh(
        fetched_at: datetime | None, usage: Mapping, ttl: timedelta, now: datetime
    ) -> bool:
        """True while a cached online block is young and its period not over."""
        end = usage.get("SESS_MR_END_DT")
        return (
            fetched_at is not None
            and now - fetched_at <= ttl
            and (end is None or end >= now.date().isoformat())
        )

    async def _refresh_online_account(self) -> None:
        now = datetime.now(TZ_ASIA_SEOUL)
        if self._is_fresh(
            self._account_fetched_at, self._online_usage, ONLINE_ACCOUNT_TTL, now
        ):
            return
        assert self.online_client is not None
        try:
            info = await self.online_client.async_get_account_info()
            usage = build_online_usage_info(info, today=now.date())
            if usage and self.online_target_custno:
                # Apartments report another identifier; keep the entry's own.
                usage["SESS_CUSTNO"] = self.online_target_custno
        except Exception as err:
            LOGGER.debug("KEPCO online account refresh failed (%s)", type(err).__name__)
            return
        if usage:
            self._online_usage = usage
            self._account_fetched_at = now

    async def _refresh_online_preview(self) -> Mapping | None:
        """Refresh the current-period bill preview (bill so far, projection).

        Returns the meter reading fetched along the way, if any.
        """
        now = datetime.now(TZ_ASIA_SEOUL)
        if self._is_fresh(
            self._preview_fetched_at, self._preview_usage, ONLINE_PREVIEW_TTL, now
        ):
            return None
        assert self.online_client is not None
        try:
            bundle = await self.online_client.async_get_bill_preview()
            usage = build_online_preview_info(bundle)
        except Exception as err:
            LOGGER.debug("KEPCO online preview refresh failed (%s)", type(err).__name__)
            return None
        # Cache even an empty answer (e.g. apartments) so it is not re-asked
        # on every poll; a later success replaces it.
        self._preview_usage = usage
        self._preview_fetched_at = now
        meter = bundle.get("meter") if isinstance(bundle, Mapping) else None
        return meter if isinstance(meter, Mapping) and meter else None

    async def _refresh_meter_time(self, meter: Mapping | None) -> None:
        """Record when the meter was last read (reusing the preview's lookup)."""
        if meter is None:
            assert self.online_client is not None
            try:
                meter = await self.online_client.async_get_meter_reading()
            except Exception as err:
                LOGGER.debug(
                    "KEPCO online meter refresh failed (%s)", type(err).__name__
                )
                return
        read_at = parse_meter_read_at(meter)
        if read_at is not None:
            self._meter_read_at = read_at

    def _apply_meter_time(self) -> None:
        """Stamp the online usage sample with the meter's reading time."""
        reading, read_at = self.last_power_planner, self._meter_read_at
        if reading is None or read_at is None:
            return
        if not timedelta(0) <= reading.observed_at - read_at <= METER_TIME_MAX_LAG:
            return
        result = self.data.get("recent_usage", {}).get("result")
        # Only touch the sample that came from powerPlanner, never legacy's.
        if isinstance(result, dict) and result.get("ST_TIME") == (
            reading.observed_at.isoformat()
        ):
            result["ST_TIME"] = read_at.isoformat()

    def _online_overlay(self) -> dict[str, Any]:
        """Account fields deep-merged with the preview; the preview wins."""
        overlay = {**self._online_usage, **self._preview_usage}
        result = {
            **self._online_usage.get("result", {}),
            **self._preview_usage.get("result", {}),
        }
        if result:
            overlay["result"] = result
        return overlay

    def _merge_online_account(self) -> None:
        """Overlay online account fields.

        While legacy is up, only fill gaps (or refresh values this overlay put
        there); while it is down, online values replace stale legacy ones.
        """
        self._apply_meter_time()
        overlay = self._online_overlay()
        if not overlay:
            return
        override = not self._legacy_available
        usage = self.data.get("usage_info")
        if not isinstance(usage, dict):
            usage = self.data["usage_info"] = {}
        result = usage.get("result")
        if not isinstance(result, dict):
            result = usage["result"] = {}
        for source, target in (
            (overlay, usage),
            (overlay.get("result", {}), result),
        ):
            for key, value in source.items():
                if key != "result" and (
                    override
                    or key in self._online_fields
                    or target.get(key) in (None, "")
                ):
                    target[key] = value
                    self._online_fields.add(key)

    def _select_recent_usage(self, legacy: dict, reading: PowerPlannerReading) -> dict:
        """Keep the newest timestamped usage sample from the two sources."""
        result = legacy.get("result") if isinstance(legacy, dict) else None
        if isinstance(result, dict) and result.get("F_AP_QT") not in (None, ""):
            measured = parse_date_value(result.get("ST_TIME"))
            if measured is not None and measured >= reading.observed_at:
                return legacy
            if measured is None and reading.is_stale():
                return legacy
        return reading.to_kepco_data()["recent_usage"]

    def get_current_usage(self):
        """현재 사용량 조회"""
        try:
            return self.data.get("recent_usage", {}).get("result", {}).get("F_AP_QT")
        except (KeyError, AttributeError):
            return None

    def get_last_month_bill(self):
        """지난달 요금 조회"""
        try:
            return (
                self.data.get("usage_info", {}).get("result", {}).get("BILL_LAST_MONTH")
            )
        except (KeyError, AttributeError):
            return None

    def get_predicted_bill(self):
        """예상 요금 조회"""
        try:
            return (
                self.data.get("usage_info", {})
                .get("result", {})
                .get("PREDICT_TOTAL_CHARGE_REV")
            )
        except (KeyError, AttributeError):
            return None

    def ingest_power_planner(
        self,
        payload: Mapping[str, Any] | str,
        *,
        observed_at: datetime | str | None = None,
        now: datetime | None = None,
    ) -> PowerPlannerReading:
        """Ingest a dma_powerPlanner payload from online.kepco.co.kr."""
        reading = parse_power_planner_payload(payload, observed_at=observed_at, now=now)
        if (
            self.last_power_planner
            and reading.observed_at < self.last_power_planner.observed_at
        ):
            return self.last_power_planner
        merged = reading.to_kepco_data()
        if self._legacy_available:
            merged["recent_usage"] = self._select_recent_usage(
                self.data.get("recent_usage", {}), reading
            )
        existing_usage = self.data.get("usage_info")
        if isinstance(existing_usage, dict):
            combined_usage = dict(existing_usage)
            existing_result = existing_usage.get("result")
            if isinstance(existing_result, dict):
                combined_result = dict(existing_result)
                combined_result.update(merged["usage_info"]["result"])
                combined_usage["result"] = combined_result
            else:
                combined_usage["result"] = merged["usage_info"]["result"]
            merged["usage_info"] = combined_usage

        self.data = {**self.data, **merged}
        self._merge_online_account()
        self.last_power_planner = reading
        self._last_update_success = reading.observed_at
        return reading

    def is_power_planner_stale(
        self,
        *,
        now: datetime | None = None,
        max_age: timedelta = DEFAULT_POWER_PLANNER_MAX_AGE,
    ) -> bool:
        """Return True if no powerPlanner reading exists or it is older than max_age."""
        if self.last_power_planner is None:
            return True
        return self.last_power_planner.is_stale(now=now, max_age=max_age)

    async def async_close_session(self):
        """Close the aiohttp session."""
        if (
            self.session
            and isinstance(self.session, aiohttp.ClientSession)
            and not self.session.closed
        ) or isinstance(self.session, AsyncSession):
            await self.session.close()
            self.session = None
