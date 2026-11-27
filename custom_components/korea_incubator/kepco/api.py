import json
import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from curl_cffi import AsyncSession, CurlError

from ..const import LOGGER
from ..utils import RSAKey
from .exceptions import KepcoApiError, KepcoAuthError, KepcoCustomerMismatchError

KST = timezone(timedelta(hours=9))


def _to_float(value) -> float:
    try:
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return 0.0


def parse_hourly_details(day: date, payload) -> list[dict]:
    """real_day/usage.do 응답을 시간별 목록으로 변환한다.

    MR_HH=h(1~24)는 (h-1)시~h시 구간이므로 start는 해당 구간의 시작 시각(KST)이다.
    한전은 아직 집계되지 않은 시간도 0.000으로 내려주므로, 사용량/잉여량이
    모두 0이 아닌 마지막 시간까지만 반환한다(그 뒤는 미집계로 간주).
    """
    details = (payload or {}).get("details") or []
    midnight = datetime(day.year, day.month, day.day, tzinfo=KST)
    points = []
    for item in details:
        hour_raw = item.get("MR_HH") or str(item.get("MR_HHMI", ""))[:2]
        try:
            hour = int(hour_raw)
        except (TypeError, ValueError):
            continue
        if not 1 <= hour <= 24:
            continue
        points.append(
            {
                "start": midnight + timedelta(hours=hour - 1),
                "usage": _to_float(item.get("F_AP_QT")),
                "export": _to_float(item.get("F_AP_QT_REV")),
            }
        )
    points.sort(key=lambda point: point["start"])
    last = -1
    for index, point in enumerate(points):
        if point["usage"] > 0 or point["export"] > 0:
            last = index
    return points[: last + 1]


_CUSTOMER_RE = re.compile(
    r'CUSTNO\s*:\s*"(\d+)"[\s\S]*?METER_ID\s*:\s*"(\d+)"',
)


def parse_customers(html: str) -> list[dict]:
    """customchoose.do HTML의 chooseArray에서 고객번호별 계기번호 목록을 만든다."""
    customers: dict[str, list[str]] = {}
    for custno, meter_id in _CUSTOMER_RE.findall(html or ""):
        meters = customers.setdefault(custno, [])
        if meter_id not in meters:
            meters.append(meter_id)
    return [{"custno": c, "meterids": m} for c, m in customers.items()]


def mask_custno(custno, visible: int = 4) -> str:
    """고객번호 앞부분을 *로 가리고 뒤 visible자리만 남긴다."""
    text = str(custno or "")
    if len(text) <= visible:
        return text
    return "*" * (len(text) - visible) + text[-visible:]


# KEPCO answers /intro.do with a 301 to this static notice page during
# maintenance (observed: HTTP 200 text/html titled "서비스 점검 안내", no login form).
_MAINTENANCE_PATH = "/html/target.html"
_MAINTENANCE_TEXT = "서비스 점검"


def _content_type(response) -> str:
    headers = getattr(response, "headers", None)
    value = headers.get("content-type", "") if headers is not None else ""
    return value.split(";", 1)[0].strip() if isinstance(value, str) else ""


def _is_maintenance_page(response) -> bool:
    path = urlsplit(str(getattr(response, "url", ""))).path
    if path.endswith(_MAINTENANCE_PATH):
        return True
    content_type = _content_type(response)
    if content_type and "html" not in content_type:
        return False
    text = getattr(response, "text", "")
    return isinstance(text, str) and _MAINTENANCE_TEXT in text[:4096]


class KepcoApiClient:
    def __init__(self, session: AsyncSession):
        self._session = session
        self._username = None
        self._password = None
        self.last_error: str | None = None
        self._custno: str | None = None
        self._customers: list[dict] | None = None

    def set_customer(self, custno: str | None):
        """이 클라이언트가 조회할 고객번호(None이면 로그인 시 기본 고객번호)."""
        self._custno = str(custno) if custno else None
        # True when the last login failure was an upstream outage, not credentials.
        self.last_error_transient = False

    def set_credentials(self, username, password):
        self._username = username
        self._password = password

    async def async_get_session_and_rsa_key(self):
        url = "https://pp.kepco.co.kr:8030/intro.do"

        result = await self._session.get(url=url)
        result.raise_for_status()
        if _is_maintenance_page(result):
            raise KepcoApiError(
                "KEPCO service is under maintenance or temporarily unavailable"
            )
        LOGGER.debug(f"Intro page response status: {result.status_code}")
        html_text = result.text

        soup = BeautifulSoup(html_text, "html.parser")

        rsa_modulus_tag = soup.find("input", {"id": "RSAModulus"})
        rsa_exponent_tag = soup.find("input", {"id": "RSAExponent"})
        sessid_tag = soup.find("input", {"id": "SESSID"})

        if not rsa_modulus_tag or not rsa_exponent_tag or not sessid_tag:
            raise KepcoAuthError(
                "Failed to get RSA modulus, exponent or SESSID from intro page HTML."
            )

        rsa_modulus = (rsa_modulus_tag.get("value") or "").strip()
        rsa_exponent = (rsa_exponent_tag.get("value") or "").strip()
        sessid = (sessid_tag.get("value") or "").strip()
        if not all((rsa_modulus, rsa_exponent, sessid)):
            raise KepcoAuthError("Empty RSA parameters or SESSID")

        return rsa_modulus, rsa_exponent, sessid

    async def async_login(self, username, password):
        self.set_credentials(username, password)
        self.last_error = None
        self.last_error_transient = False
        if not username or not password:
            self.last_error = "Username and password are required"
            return False
        try:
            (
                rsa_modulus,
                rsa_exponent,
                sessid,
            ) = await self.async_get_session_and_rsa_key()
        except KepcoAuthError as e:
            LOGGER.error(f"KEPCO Login failed: {e}")
            self.last_error = str(e)
            return False
        except KepcoApiError as e:
            self.last_error = str(e)
            self.last_error_transient = True
            LOGGER.warning("KEPCO login unavailable: %s", e)
            return False
        except (CurlError, OSError) as err:
            self.last_error = f"KEPCO session request failed ({type(err).__name__})"
            self.last_error_transient = True
            LOGGER.warning(self.last_error)
            return False

        try:
            rsa_key = RSAKey()
            rsa_key.set_public(rsa_modulus, rsa_exponent)

            encrypted_username_hex = rsa_key.encrypt(username)
            encrypted_password_hex = rsa_key.encrypt(password)

            if not encrypted_username_hex or not encrypted_password_hex:
                raise ValueError("RSA encryption failed")

        except (ValueError, TypeError, OverflowError) as e:
            LOGGER.error(f"RSA encryption failed: {e}")
            self.last_error = f"RSA encryption failed: {e}"
            return False

        user_id = f"{sessid}_{encrypted_username_hex}"
        user_pw = f"{sessid}_{encrypted_password_hex}"

        login_url = "https://pp.kepco.co.kr:8030/login"

        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": "https://pp.kepco.co.kr:8030/intro.do",
            "Cookie": f"JSESSIONID={sessid}",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
            "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip, deflate, br",
            "Connection": "keep-alive",
        }

        try:
            response = await self._session.post(
                login_url,
                data={"USER_ID": user_id, "USER_PW": user_pw},
                headers=headers,
                allow_redirects=True,
            )
            LOGGER.debug(f"Login response status: {response.status_code}")
            if response.status_code == 200 and "confirmInfo.do" in str(response.url):
                if self._custno and not await self._select_customer(self._custno):
                    return False
                return True
            if response.status_code >= 500 or _is_maintenance_page(response):
                self.last_error = (
                    f"KEPCO service unavailable during login (HTTP {response.status_code})"
                )
                self.last_error_transient = True
            else:
                self.last_error = f"HTTP {response.status_code}: login rejected"
            LOGGER.warning("KEPCO %s", self.last_error)
            return False
        except (CurlError, OSError) as e:
            self.last_error = f"Login request failed ({type(e).__name__})"
            self.last_error_transient = True
            LOGGER.warning("KEPCO %s", self.last_error)
            return False

    async def _select_customer(self, custno: str) -> bool:
        """서버 세션의 고객번호를 전환한다(세션별로 저장되므로 로그인마다 필요)."""
        try:
            page = await self._session.get(
                "https://pp.kepco.co.kr:8030/common/customchoose.do"
            )
            customers = parse_customers(page.text)
            self._customers = customers
            match = next((c for c in customers if c["custno"] == custno), None)
            if match is None:
                self.last_error = "Selected customer number not found in account"
                LOGGER.warning("KEPCO %s", self.last_error)
                return False
            result = await self._session.post(
                "https://pp.kepco.co.kr:8030/common/customchoosechange.do",
                json={"custno": custno, "meterids": ",".join(match["meterids"])},
            )
            if result.status_code != 200:
                self.last_error = f"HTTP {result.status_code}: customer switch failed"
                LOGGER.warning("KEPCO %s", self.last_error)
                return False
            return True
        except (CurlError, OSError) as err:
            self.last_error = f"Customer switch failed ({type(err).__name__})"
            LOGGER.warning("KEPCO %s", self.last_error)
            return False

    async def async_get_customers(self) -> list[dict]:
        """로그인된 계정의 고객번호 목록: [{"custno", "meterids"}]"""
        for attempt in range(2):
            response = await self._session.get(
                "https://pp.kepco.co.kr:8030/common/customchoose.do"
            )
            if str(response.url).split("?", 1)[0].endswith(("/login", "/intro.do")):
                if attempt == 0 and await self.async_login(
                    self._username, self._password
                ):
                    continue
                if self.last_error_transient:
                    raise KepcoApiError(
                        self.last_error or "KEPCO is temporarily unavailable"
                    )
                raise KepcoAuthError("KEPCO session expired; authentication failed")
            if response.status_code >= 400:
                raise KepcoApiError(f"KEPCO API returned HTTP {response.status_code}")
            self._customers = parse_customers(response.text)
            return self._customers
        return []

    async def _request(self, method, url, **kwargs):
        """요청 후 응답의 고객번호(SESS_CUSTNO)가 선택한 번호와 같은지 검증한다.

        전환 상태가 서버 쪽에서 다른 항목/브라우저 때문에 바뀌었을 수 있으므로,
        다르면 다시 전환 후 재시도하고 그래도 다르면 데이터를 버린다.
        점검 페이지/5xx/네트워크 오류는 일시적 KepcoApiError로 올린다.
        """
        relogged = False
        reselected = 0
        while True:
            response = await self._session.request(method, url, **kwargs)
            if _is_maintenance_page(response):
                raise KepcoApiError(
                    "KEPCO service is under maintenance or temporarily unavailable"
                )
            redirected_to_login = (
                str(response.url).split("?", 1)[0].endswith(("/login", "/intro.do"))
            )
            if response.status_code in (401, 403) or redirected_to_login:
                if not relogged and await self.async_login(
                    self._username, self._password
                ):
                    relogged = True
                    continue
                if self.last_error_transient:
                    raise KepcoApiError(
                        self.last_error or "KEPCO is temporarily unavailable"
                    )
                raise KepcoAuthError("KEPCO session expired; authentication failed")
            if response.status_code >= 400:
                raise KepcoApiError(f"KEPCO API returned HTTP {response.status_code}")
            try:
                payload = json.loads(response.text)
            except ValueError as err:
                raise KepcoApiError(
                    "KEPCO API returned a non-JSON response "
                    f"(HTTP {response.status_code}, "
                    f"content-type={_content_type(response) or 'unknown'}, "
                    f"path={urlsplit(str(response.url)).path})"
                ) from err
            expected = self._custno
            actual = payload.get("SESS_CUSTNO") if isinstance(payload, dict) else None
            if not expected or actual is None or str(actual) == expected:
                return payload
            LOGGER.debug(
                "KEPCO response for %s while %s expected; re-selecting",
                mask_custno(actual),
                mask_custno(expected),
            )
            if reselected < 2 and await self._select_customer(expected):
                reselected += 1
                continue
            raise KepcoCustomerMismatchError(
                f"KEPCO returned data for customer {mask_custno(actual)}, "
                f"expected {mask_custno(expected)}; data discarded"
            )

    async def async_get_recent_usage(self):
        url = "https://pp.kepco.co.kr:8030/low/main/recent_usage.do"
        return await self._request("POST", url, json={})

    async def async_get_usage_info(self):
        url = "https://pp.kepco.co.kr:8030/low/main/usage_info.do"
        return await self._request("POST", url, json={"tou": "N"})

    async def async_get_hourly(self, day: date) -> list[dict]:
        """하루치 시간별 사용량(수전)과 잉여량(역송)을 함께 조회한다."""
        url = "https://pp.kepco.co.kr:8030/low/real/real_day/usage.do"
        payload = await self._request(
            "POST", url, json={"SEARCH_DT": day.strftime("%Y-%m-%d")}
        )
        return parse_hourly_details(day, payload)

    async def async_get_hourly_usage(self, day: date) -> list[tuple[datetime, float]]:
        """시간별 사용량(kWh): [(구간 시작 시각, 값)]"""
        return [(p["start"], p["usage"]) for p in await self.async_get_hourly(day)]

    async def async_get_hourly_export(self, day: date) -> list[tuple[datetime, float]]:
        """시간별 잉여량(태양광 역송, kWh): [(구간 시작 시각, 값)]"""
        return [(p["start"], p["export"]) for p in await self.async_get_hourly(day)]
