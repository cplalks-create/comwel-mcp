# -*- coding: utf-8 -*-
"""근로복지공단 공공데이터 API 호출 모듈.

- 질병판정서 조회 서비스: apis.data.go.kr/B490001/jilbyeongPstateInfoService
- 심사결정서 조회 서비스: apis.data.go.kr/B490001/simsaPstateInfoService
- 산재보험 판례 판결문 조회 서비스: apis.data.go.kr/B490001/sjbPrecedentInfoService

인증키는 환경변수 DATA_GO_KR_KEY 에서 읽고, 없으면 Windows 사용자 환경변수(레지스트리)에서 읽는다.
(환경변수를 저장한 뒤 Claude 앱을 다시 켜지 않아도 동작하게 하려는 것)
"""
from __future__ import annotations

import os
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Callable, TypeVar

T = TypeVar("T")

JILBYEONG_BASE = "https://apis.data.go.kr/B490001/jilbyeongPstateInfoService/"
PRECEDENT_BASE = "https://apis.data.go.kr/B490001/sjbPrecedentInfoService/"
KEY_ENV_NAME = "DATA_GO_KR_KEY"
TIMEOUT_SEC = 60
RETRY_COUNT = 3

# 분류 코드 목록 조회 기능 이름 (응답 태그 → 기능 이름)
JILBYEONG_CODE_OPS = {
    "kinda": "getSimuiResultYuhyeongPstate",   # 심의결과
    "kindb": "getJikjongYuhyeongPstate",       # 직종유형
    "kindc": "getJilbyeongGubunPstate",        # 질병구분
}
PRECEDENT_CODE_OPS = {
    "kinda": "getSjbPrecedentResultYuhyeongPstate",  # 판결결과
    "kindb": "getSjbSageonYuhyeongPstate",           # 사건유형
    "kindc": "getSjbSagoJilbyeongGubunPstate",       # 사고/질병 구분
}
SIMSA_BASE = "https://apis.data.go.kr/B490001/simsaPstateInfoService/"

# 같은 구조(분류 3종 + 제목 검색 tq + 본문 검색 cq)를 가진 '결정서류' 서비스
CASE_SERVICES: dict[str, dict[str, object]] = {
    "jilbyeong": {   # 질병판정서 — 제목(title)=업종명
        "base": JILBYEONG_BASE,
        "codes": JILBYEONG_CODE_OPS,
        "count": "getJilbyeongYuhyeongByCountPstate",
        "title_op": "getJilbyeongResultEopjongPstate",
        "content_op": "getJilbyeongResultNaeyongPstate",
    },
    "simsa": {       # 심사결정서 — 제목(title)=사건명
        "base": SIMSA_BASE,
        "codes": {
            "kinda": "getSimsaResultYuhyeongPstate",   # 심사결과
            "kindb": "getChungguYuhyeongPstate",       # 청구유형
            "kindc": "getJaengjeomGubunPstate",        # 쟁점유형 구분
        },
        "count": "getSimsaYuhyeongByCountPstate",
        "title_op": "getSimsaResultSageonPstate",
        "content_op": "getSimsaResultNaeyongPstate",
    },
}


class ComwelApiError(Exception):
    """API 호출 실패(인증키 오류, 서버 오류, 통신 오류 등).

    transient=True 는 잠시 뒤 다시 하면 될 수 있는 실패(통신 오류·서버 일시 오류)다.
    인증키·활용신청·호출 한도 문제처럼 기다려도 풀리지 않는 실패는 False 다.
    """

    transient = False


PATIENT_WAITS = (10.0, 30.0, 60.0)   # 전체 내려받기에서 한 쪽이 일시 오류로 실패했을 때 기다리는 시간(초)


def patiently(fetch: Callable[[], T], beat: Callable[[], object] | None = None) -> T:
    """전체 내려받기용: 일시 오류면 10초·30초·60초를 기다렸다 다시 부른다(그래도 실패하면 그 오류를 그대로 낸다).

    보관본 하나를 받으려면 수십 번을 연달아 불러야 해서, 한 번의 일시 오류(HTTP 500 등)로 전체가 무산되지 않게 한다.
    검색처럼 사용자가 기다리는 호출에는 쓰지 않는다. beat 는 기다리기 전에 부르는 '아직 받는 중' 신호다.
    """
    for wait in (*PATIENT_WAITS, None):
        try:
            return fetch()
        except ComwelApiError as exc:
            if wait is None or not exc.transient:
                raise
            if beat:
                beat()
            time.sleep(wait)
    raise AssertionError("여기에 올 수 없음")


def load_service_key() -> str:
    """공공데이터포털 인증키를 읽는다(환경변수 → Windows 사용자 환경변수 순)."""
    key = os.environ.get(KEY_ENV_NAME, "").strip()
    if not key and os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as reg:
                key = str(winreg.QueryValueEx(reg, KEY_ENV_NAME)[0]).strip()
        except OSError:
            key = ""
    if not key:
        raise ComwelApiError(
            f"인증키가 없습니다. 공공데이터포털 인증키(Decoding)를 환경변수 {KEY_ENV_NAME}에 저장해 주세요."
        )
    # Encoding 키(%2B 등)를 넣은 경우에도 동작하도록 한 번 풀어 둔다
    return urllib.parse.unquote(key) if "%" in key else key


def _request(url: str) -> ET.Element:
    """URL을 호출해 XML 루트를 돌려준다. 일시 오류는 재시도한다."""
    last_error: Exception | None = None
    for attempt in range(RETRY_COUNT):
        try:
            with urllib.request.urlopen(url, timeout=TIMEOUT_SEC) as resp:
                raw = resp.read()
            root = ET.fromstring(raw)
            break
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):  # 키는 맞지만 이 API를 활용신청하지 않은 경우 등
                raise ComwelApiError(
                    f"접근 거부(HTTP {exc.code}): 공공데이터포털에서 이 API의 '활용신청'을 했는지 확인해 주세요. "
                    "(신청 직후에는 반영까지 최대 1시간 걸릴 수 있습니다.)"
                ) from exc
            last_error = exc
            time.sleep(1.5 * (attempt + 1))
        except (urllib.error.URLError, TimeoutError, ET.ParseError, ConnectionError) as exc:
            last_error = exc
            time.sleep(1.5 * (attempt + 1))
    else:
        error = ComwelApiError(f"API 통신 실패: {last_error}")
        error.transient = True
        raise error

    # 인증키 오류 등은 별도 형식으로 온다
    if root.tag == "OpenAPI_ServiceResponse":
        msg = root.findtext(".//returnAuthMsg") or root.findtext(".//errMsg") or "알 수 없는 오류"
        code = (root.findtext(".//returnReasonCode") or "").strip()
        raise ComwelApiError(f"공공데이터포털 오류({code}): {msg}{error_hint(code)}")
    result_code = (root.findtext("./header/resultCode") or "").strip() or None
    if result_code not in (None, "00"):
        raise ComwelApiError(
            f"API 오류({result_code}): {root.findtext('./header/resultMsg')}{error_hint(result_code)}")
    return root


# 공공데이터포털 공통 오류 코드 가운데 사용자가 조치할 수 있는 것
ERROR_HINTS = {
    "20": "이 API의 활용신청이 되어 있는지 확인해 주세요.",
    "22": "오늘 호출 한도(API마다 하루 10,000번)를 넘었습니다. 내일 다시 시도해 주세요.",
    "30": "공공데이터포털에서 이 API를 활용신청했는지, 일반 인증키(Decoding)를 저장했는지 확인해 주세요. "
          "신청 직후에는 반영까지 최대 1시간 걸릴 수 있습니다.",
    "31": "인증키 활용기간이 끝났습니다. 공공데이터포털 마이페이지에서 활용기간을 연장해 주세요.",
}


def error_hint(code: str | None) -> str:
    """오류 코드에 맞는 조치 안내(없으면 빈 문자열)."""
    hint = ERROR_HINTS.get((code or "").strip().lstrip("0") or "0")
    return f" → {hint}" if hint else ""


def _items(root: ET.Element) -> list[dict[str, str]]:
    """응답의 <item> 목록을 사전 목록으로 바꾼다(빈 item은 버림)."""
    rows: list[dict[str, str]] = []
    for item in root.iter("item"):
        row = {child.tag: (child.text or "").strip() for child in item}
        if any(row.values()):
            rows.append(row)
    return rows


def _total(root: ET.Element) -> int:
    """응답의 totalCount 값."""
    text = root.findtext(".//totalCount")
    return int(text) if text and text.isdigit() else 0


def _clean(params: dict[str, object]) -> dict[str, object]:
    """빈 값 파라미터를 뺀다."""
    return {k: v for k, v in params.items() if v not in (None, "")}


class ComwelClient:
    """공단 API(질병판정서·심사결정서·판례)를 호출하는 클라이언트."""

    def __init__(self, service_key: str | None = None) -> None:
        """인증키를 받아 둔다(없으면 환경에서 읽음)."""
        self._key = service_key

    @property
    def key(self) -> str:
        """인증키(처음 쓸 때 읽음)."""
        if self._key is None:
            self._key = load_service_key()
        return self._key

    def _call(self, base: str, op: str, key_param: str, params: dict[str, object]) -> ET.Element:
        """기능 하나를 호출한다."""
        query = {key_param: self.key, **_clean(params)}
        return _request(base + op + "?" + urllib.parse.urlencode(query))

    # ── 결정서류(질병판정서·심사결정서) ─────────────────────
    def case_codes(self, svc: str, kind: str) -> list[str]:
        """분류 코드 목록. svc='jilbyeong'|'simsa', kind='kinda'|'kindb'|'kindc'."""
        conf = CASE_SERVICES[svc]
        root = self._call(conf["base"], conf["codes"][kind], "serviceKey",  # type: ignore[index]
                          {"pageNo": 1, "numOfRows": 1000})
        return [r[kind] for r in _items(root) if r.get(kind)]

    def case_count(self, svc: str, kinda: str = "", kindb: str = "", kindc: str = "",
                   tq: str = "", cq: str = "") -> int:
        """조건에 맞는 결정서 건수."""
        conf = CASE_SERVICES[svc]
        root = self._call(conf["base"], conf["count"], "serviceKey",  # type: ignore[arg-type]
                          {"kinda": kinda, "kindb": kindb, "kindc": kindc, "tq": tq, "cq": cq,
                           "pageNo": 1, "numOfRows": 1})
        text = root.findtext(".//cnt")
        return int(text) if text and text.isdigit() else 0

    def case_page(self, svc: str, page: int, size: int, kinda: str = "", kindb: str = "",
                  kindc: str = "", tq: str = "", cq: str = "") -> tuple[int, list[dict[str, str]]]:
        """결정서 한 페이지(총건수, 항목 목록). 본문 검색어가 있으면 내용 조회, 제목 검색어만 있으면 제목 조회."""
        conf = CASE_SERVICES[svc]
        common = {"kinda": kinda, "kindb": kindb, "kindc": kindc, "pageNo": page, "numOfRows": size}
        if tq and not cq:
            root = self._call(conf["base"], conf["title_op"], "serviceKey",  # type: ignore[arg-type]
                              {**common, "tq": tq})
        else:
            root = self._call(conf["base"], conf["content_op"], "serviceKey",  # type: ignore[arg-type]
                              {**common, "cq": cq})
        return _total(root), _items(root)

    # ── 산재 판례 ─────────────────────────────────────────
    def precedent_codes(self, kind: str) -> list[str]:
        """판례 분류 코드 목록(kinda=판결결과, kindb=사건유형, kindc=사고/질병 구분)."""
        root = self._call(PRECEDENT_BASE, PRECEDENT_CODE_OPS[kind], "ServiceKey",
                          {"pageNo": 1, "numOfRows": 1000})
        return [r[kind] for r in _items(root) if r.get(kind)]

    def precedent_page(self, page: int, size: int) -> tuple[int, list[dict[str, str]]]:
        """판례 판결문 한 페이지(총건수, 항목 목록)."""
        root = self._call(PRECEDENT_BASE, "getSjbPrecedentNaeyongPstate", "ServiceKey",
                          {"pageNo": page, "numOfRows": size})
        return _total(root), _items(root)
