# -*- coding: utf-8 -*-
"""근로복지공단 산재판례·업무상질병판정서·심사결정서 MCP 서버.

실행(Claude가 자동으로 띄움):
    py -X utf8 <설치 폴더>/comwel-mcp/src/server.py
"""
from __future__ import annotations

import sys
import threading
from collections import Counter, OrderedDict
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Callable, Literal

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402
from pydantic import Field  # noqa: E402

import auto_update  # noqa: E402
import pdf_export  # noqa: E402
import update_check  # noqa: E402
from api_client import ComwelApiError, ComwelClient  # noqa: E402
from pdf_export import BrowserNotFound, PdfError, SiteUnavailable  # noqa: E402
from search import WHITESPACE, compact, flat, fold, head_of, matches, order_text, parse_query, snippets  # noqa: E402
from search import verify_quote as check_quote  # noqa: E402
from store import Store, case_year  # noqa: E402
from sync_archives import LABELS, sync_one  # noqa: E402

SCAN_LIMIT = 3000          # (보관본이 없을 때) 여러 단어 검색 시 공단 서버에서 훑어 오는 최대 건수
SCAN_PAGE = 1000
MAX_SIZE = 50
MAX_PDF = 20               # save_pdf 한 번에 저장하는 최대 건수(공단 사이트 부담 방지)
SOURCE_PAN = "출처: 근로복지공단 「산재보험 판례 판결문 조회 서비스」(공공데이터포털 OpenAPI), PC 보관본"

# 결정서류(질병판정서·심사결정서) 종류별 표시 정보
CASES: dict[str, dict[str, str]] = {
    "jilbyeong": {
        "name": "질병판정서",
        "number": "판정위 사건번호",
        "kinda": "심의결과", "kindb": "직종", "kindc": "질병구분", "title": "업종",
        "title_param": "업종",
        "source": "출처: 근로복지공단 「질병판정서 조회 서비스」(공공데이터포털 OpenAPI)",
        "search_tool": "search_disease_rulings",
        "verify_name": "판정서",
    },
    "simsa": {
        "name": "심사결정서",
        "number": "심사사건번호",
        "kinda": "심사결과", "kindb": "청구유형", "kindc": "쟁점유형", "title": "사건명",
        "title_param": "사건명",
        "source": "출처: 근로복지공단 「심사결정서 조회 서비스」(공공데이터포털 OpenAPI)",
        "search_tool": "search_review_decisions",
        "verify_name": "심사결정서",
    },
}
VERIFY_SOURCES = {"판정서": "jilbyeong", "심사결정서": "simsa"}

INSTRUCTIONS = """근로복지공단 공개 자료 3종을 PC 보관본에서 검색한다(전체를 받아 두고 그 안에서 찾는다).
- 질병판정서: 업무상질병판정위원회 판정서(약 6만 건).
- 심사결정서: 공단 산재보험 심사청구(소송 전 불복 단계) 결정서(공개 3,000건).
  공개분은 2017년 접수 사건 중 사건번호 20170006001~20170009097 구간의 3,000건뿐이다(원처분 대부분 2017년, 결정 2017~2018년).
  2018년 이후 사건은 이 API에 없다. 최근 경향으로 일반화하지 말고, 최근 사례가 필요하면 공단 홈페이지 [실무자료]의
  연도별 「심사결정사례집」(PDF)을 사용자가 내려받아 주도록 안내한다(공단 홈페이지는 자동 수집 금지).
- 산재 판례: 근로복지공단이 당사자인 산재 소송 판결문(약 3만 5천 건).
보관본은 Claude를 켤 때 7일마다 자동으로 확인해 바뀌었으면(또는 30일마다) 다시 받는다. 사용자에게 수동 갱신을 권할 필요 없다.
질병판정서·심사결정서 보관본을 아직 받지 않았으면(설치·업데이트 직후 몇 분) 공단 서버 검색으로 대신하고, 결과에 그렇게 적힌다.
(산재보험재심사위원회 재결·행정심판 재결은 korean-law MCP의 search_decisions(domain='iaciac'·'admin_appeal')로 찾는다.)

단어 검색 요령(사용자는 사건번호가 아니라 평소 쓰는 말로 찾는다):
1. 같은 것을 문서마다 다른 말로 적는다. 사용자가 쓴 말을 같은 뜻의 다른 말(의학용어·한자어·직종명)로 넓혀 | 로 묶어 검색한다.
   예: 무릎 → 무릎|슬관절|반월상|반달연골 / 어깨 → 어깨|견관절|회전근개 / 허리 → 허리|요추|추간판 /
       형틀목수 → 형틀목수|형틀목공|거푸집 / 급식 조리 → 급식|조리실무사|조리원|조리사
   띄어 쓴 묶음끼리는 '모두 포함'이다. 띄어쓰기 차이는 무시된다('형틀 목수' = '형틀목수').
2. 질병판정서에서 특정 부위·질병 '사건'을 찾을 때는 keywords 가 아니라 diagnosis(신청 상병 한정)에 넣는다.
   keywords(본문 전체)는 과거 병력·다른 부위 언급까지 걸려서, 예컨대 본문에 '슬관절'이 스친 허리 사건이 섞인다.
   예: 형틀목수의 무릎 사건 → keywords="형틀목수|형틀목공|거푸집", diagnosis="무릎|슬관절|반월상|반달연골"
3. 결과 머리의 '심의결과별 건수'는 같은 조건의 전체 분포다. 인정·불인정 양쪽을 함께 보고, 한쪽만 골라 일반화하지 않는다.
   결과는 판정번호 연도가 최신인 것부터 나온다. 건수가 많으면 page 를 넘기거나 조건을 더한다.

인용 원칙(할루시네이션 방지):
1. 판정서·결정서·판결문 문장을 인용할 때는 먼저 verify_quote 로 원문과 글자 대조를 하고, 일치한 문장만 따옴표로 인용한다.
   요약·재구성한 내용은 인용부호 없이 '취지'로만 쓴다.
2. API 결과에는 날짜 칸이 없다. 판정서의 공식 판정번호·판정일, 판례의 재판부·선고일은 get_disease_ruling·get_precedent 가
   근로복지공단 공개 사이트에서 확인해 보여 준다. 서면에는 그 값만 쓰고, 확인되지 않으면 '확인 필요'로 둔다(짐작 금지).
   심사결정서는 공개 사이트가 없어 결정일을 확인할 수 없다(본문에 적힌 날짜만 쓸 것).
3. 공개 질병판정서에는 정신질환·자해(자살) 사건이 거의 없다(각 2건 수준). 이 분야는 '공개 자료 없음'으로 보고한다.
4. 원문에 ○○○ 등으로 가려진 개인정보는 추측해 채우지 않는다.

근거자료 PDF:
- 사용자가 판정서·판결문을 사건 근거자료로 PDF 저장하길 원하면 save_pdf 를 쓴다(사건 폴더 경로를 folder 로 넘기면 그 폴더에 저장).
- 질병판정서·판례는 공단 공개 사이트의 [프린트] 화면을 그대로 PDF로 저장한다. 모든 쪽 아래에 출력 일시·원본 주소·쪽 번호가 찍힌다.
- 심사결정서는 공개 화면이 없어 API 원문을 그대로 옮긴 '원문 출력본'으로 저장한다.
- 어느 경우든 공단이 발급한 공식 문서(정본·등본)가 아니라 '공개 자료 출력본'이라는 점을 사용자에게 알린다.
  제출처(노동위원회·공단·법원)에서 증거로 받아들이는지는 사용자가 판단할 일이다.

새 버전 알림:
- 결과 끝에 [comwel 업데이트 알림]이 붙어 있으면 사용자에게 한 줄로 전한다. 설치는 사용자가 원할 때만,
  저장소의 INSTALL_FOR_CLAUDE.md 업데이트 절차로 한다(묻지 않고 설치하지 말 것). 바뀐 내용은 check_update 로 확인한다.
"""

mcp = MCPServer(name="comwel", instructions=INSTRUCTIONS)
_client = ComwelClient()
_store = Store()
_scan_cache: OrderedDict[object, object] = OrderedDict()   # 최근 검색 결과(쪽 넘김용)
_scan_lock = threading.Lock()   # Claude가 도구를 동시에 여러 개 부르면 서로 다른 스레드에서 실행된다


def _tool(title: str, read_only: bool = True):
    """도구 등록. 결과는 일반 글로 돌려주고({"result": ...}로 싸지 않음), 읽기 전용 여부를 Claude에 알린다.

    검색·열람 도구는 PC의 보관본(캐시)만 채울 뿐 사용자 파일을 바꾸지 않으므로 읽기 전용으로 표시한다.
    """
    return mcp.tool(title=title, structured_output=False,
                    annotations=ToolAnnotations(title=title, read_only_hint=read_only, destructive_hint=False))


def _update_notice() -> str:
    """새 버전 알림 한 줄(없으면 빈 문자열). 알림 확인 문제로 검색이 실패하면 안 됨."""
    try:
        return update_check.notice(_store)
    except Exception:
        return ""


def _clamp(size: int, page: int) -> tuple[int, int]:
    """페이지 크기·번호를 허용 범위로."""
    return max(1, min(MAX_SIZE, int(size))), max(1, int(page))


# ── 결정서류 공통 ───────────────────────────────────────────
@dataclass(frozen=True)
class CaseQuery:
    """결정서 검색 조건 한 벌(검색 결과를 잠시 보관할 때 열쇠로도 쓴다)."""

    svc: str
    groups: tuple[tuple[str, ...], ...] = ()         # 본문: 묶음 안은 '또는', 묶음끼리는 '그리고'
    excludes: tuple[str, ...] = ()                   # 본문에 있으면 뺀다
    head_groups: tuple[tuple[str, ...], ...] = ()    # 주문(신청 상병)에만 적용
    head_excludes: tuple[str, ...] = ()
    title: str = ""                                  # 업종·사건명 일부
    kinda: str = ""
    kindb: str = ""
    kindc: str = ""
    year_from: int = 0
    year_to: int = 0

    @property
    def api_filters(self) -> dict[str, str]:
        """공단 서버에 넘기는 분류 조건."""
        return {"kinda": self.kinda, "kindb": self.kindb, "kindc": self.kindc}


def _cached(key: object, loader: Callable[[], Any]) -> Any:
    """검색 결과를 최근 8개까지 잠시 보관한다(쪽을 넘길 때 다시 훑지 않도록)."""
    with _scan_lock:
        if key in _scan_cache:
            _scan_cache.move_to_end(key)
            return _scan_cache[key]
    value = loader()
    with _scan_lock:
        _scan_cache[key] = value
        while len(_scan_cache) > 8:
            _scan_cache.popitem(last=False)
    return value


def _one_line(text: str, limit: int) -> str:
    """여러 줄 글을 한 줄로 줄여 limit 자까지만."""
    line = WHITESPACE.sub(" ", text or "").strip()
    return line if len(line) <= limit else line[:limit] + "…"


def _fmt_case(svc: str, no: int, r: dict, terms: list[str]) -> str:
    """결정서 한 건을 목록 형식으로(분류 + 주문 + 검색어 주변 발췌)."""
    c = CASES[svc]
    accnum = r.get("accnum", "")
    content = r.get("noncontent", "") or r.get("content", "")
    year = case_year(svc, accnum) if svc == "jilbyeong" else None
    lines = [
        f"### {no}. {c['number']} {accnum}" + (f" ({year}년 판정번호)" if year else ""),
        f"- {c['kinda']}: {r.get('kinda', '')} | {c['kindc']}: {r.get('kindc', '')} | "
        f"{c['kindb']}: {r.get('kindb', '')} | {c['title']}: {r.get('title', '')}",
    ]
    order = _one_line(order_text(content), 300)
    if order:
        lines.append(f"- 주문: {order}")
    if terms:
        for s in snippets(content, terms):
            lines.append(f"- 발췌: {s}")
    return "\n".join(lines)


def _archive_status(svc: str) -> str:
    """결정서 보관본 상태 한 줄."""
    name = CASES[svc]["name"]
    info = _store.archive_info(svc)
    if info:
        return f"{name} 보관본 기준: {info['at']} 내려받음, {info['count']:,}건"
    if auto_update.lock_for(_store).is_locked():
        return f"{name} 보관본을 받는 중입니다(몇 분). 다 받으면 PC 보관본 검색으로 바뀝니다."
    return (f"{name} 보관본이 아직 없습니다. 다음에 Claude를 켤 때 자동으로 받습니다"
            f"(지금 받으려면 update_precedents(source='{CASES[svc]['verify_name']}')).")


def _local_ok(q: CaseQuery, r: dict[str, str]) -> bool:
    """공단 서버에서 받은 한 건이 나머지 조건(PC에서 거르는 조건)에 맞는지."""
    content = r.get("noncontent", "")
    if not matches(fold(content), q.groups, list(q.excludes)):
        return False
    if q.title and fold(q.title) not in fold(r.get("title", "")):
        return False
    if (q.head_groups or q.head_excludes) and not matches(head_of(content), q.head_groups, list(q.head_excludes)):
        return False
    if q.year_from or q.year_to:
        year = case_year(q.svc, r.get("accnum", "")) or 0
        if (q.year_from and year < q.year_from) or (q.year_to and year > q.year_to):
            return False
    return True


def _scan_remote(q: CaseQuery) -> tuple[list[dict[str, str]], bool, int]:
    """(보관본이 없을 때) 가장 드문 묶음의 낱말로 공단 서버에서 받은 뒤 PC에서 나머지 조건으로 거른다.

    돌려주는 값: (걸러진 결과, 일부만 훑었는지, 훑은 건수)
    """
    filters = q.api_filters
    api_groups = [*q.groups, *q.head_groups]   # 주문에 있는 말은 본문에도 있다
    if api_groups:
        counts = [sum(_client.case_count(q.svc, cq=w, tq=q.title, **filters) for w in g) for g in api_groups]
        calls: list[dict[str, str]] = [{"cq": w} for w in api_groups[counts.index(min(counts))]]
    else:
        calls = [{"tq": q.title}]
    collected: dict[str, dict[str, str]] = {}
    scanned, partial = 0, False
    for api_args in calls:
        page, got, total = 1, 0, None
        while scanned < SCAN_LIMIT:
            total, items = _client.case_page(q.svc, page, SCAN_PAGE, **api_args, **filters)
            got += len(items)
            scanned += len(items)
            for r in items:
                collected.setdefault(r.get("accnum", ""), r)
            if not items or got >= total:
                break
            page += 1
        if total is None or got < total:
            partial = True
    result = [r for r in collected.values() if _local_ok(q, r)]
    result.sort(key=lambda r: (case_year(q.svc, r.get("accnum", "")) or 0, r.get("accnum", "")), reverse=True)
    _store.save_cases(q.svc, result)
    return result, partial, scanned


def _search_remote(q: CaseQuery, page: int, size: int) -> tuple[int, list[dict[str, str]], bool, int]:
    """(보관본이 없을 때) 공단 서버 검색. (총건수, 이 쪽의 결과, 일부만 훑었는지, 훑은 건수)."""
    one_word = len(q.groups) == 1 and len(q.groups[0]) == 1 and not q.title
    simple = not (q.excludes or q.head_groups or q.head_excludes or q.year_from or q.year_to)
    if simple and (one_word or not q.groups):   # 공단 서버 검색 한 번으로 끝나는 경우
        total, items = _client.case_page(
            q.svc, page, size, cq=q.groups[0][0] if q.groups else "", tq=q.title, **q.api_filters)
        _store.save_cases(q.svc, items)
        return total, items, False, 0
    rows, partial, scanned = _cached(("remote", q), lambda: _scan_remote(q))
    return len(rows), rows[(page - 1) * size: page * size], partial, scanned


def _search_cases(svc: str, keywords: str, title_q: str, filters: dict[str, str], page: int, size: int,
                  diagnosis: str = "", year_from: int = 0, year_to: int = 0) -> str:
    """결정서 검색 공통 처리. 보관본을 다 받았으면 PC에서, 아니면 공단 서버에서 찾는다."""
    c = CASES[svc]
    size, page = _clamp(size, page)
    groups, excludes = parse_query(keywords)
    head_groups, head_excludes = parse_query(diagnosis)
    q = CaseQuery(
        svc=svc, groups=tuple(tuple(g) for g in groups), excludes=tuple(excludes),
        head_groups=tuple(tuple(g) for g in head_groups), head_excludes=tuple(head_excludes),
        title=title_q.strip(), kinda=filters.get("kinda", "").strip(), kindb=filters.get("kindb", "").strip(),
        kindc=filters.get("kindc", "").strip(), year_from=max(0, int(year_from or 0)), year_to=max(0, int(year_to or 0)))
    info = _store.archive_info(svc)
    notes: list[str] = []
    try:
        if info:
            # 심의결과 조건은 빼고 훑는다 — 같은 조건에서 인정·불인정이 몇 건씩인지 함께 보여 주기 위해
            wide = replace(q, kinda="")
            pairs = _cached(("local", info.get("ts"), wide), lambda: _store.scan_cases(
                svc, wide.groups, list(wide.excludes), head=wide.head_groups, head_excludes=list(wide.head_excludes),
                title=wide.title, kindb=wide.kindb, kindc=wide.kindc,
                year_from=wide.year_from or None, year_to=wide.year_to or None))
            picked = [accnum for accnum, kinda in pairs if not q.kinda or kinda == q.kinda]
            total = len(picked)
            items: list[dict] = _store.get_cases(svc, picked[(page - 1) * size: page * size])
            dist = Counter(kinda or "(빈칸)" for _, kinda in pairs)
            if pairs:
                scope = f"{c['kinda']} 조건을 뺀 전체 {len(pairs):,}건" if q.kinda else "같은 조건 전체"
                notes.append(f"- {c['kinda']}별 건수({scope}): "
                             + " · ".join(f"{k} {n:,}" for k, n in dist.most_common()))
            if total > size:
                notes.append(f"- 정렬: {'판정번호 연도' if svc == 'jilbyeong' else '사건번호'} 최신순, "
                             f"전체 {-(-total // size):,}쪽")
            if not items:
                hint = ["검색 결과가 없습니다."]
                if q.kinda and pairs:
                    hint.append(f"{c['kinda']} 조건을 빼면 {len(pairs):,}건이 있습니다.")
                elif page > 1 and total:
                    hint.append(f"결과는 {-(-total // size):,}쪽까지입니다.")
                else:
                    hint.append("같은 뜻의 다른 말을 | 로 묶어 넓혀 보세요(예: 무릎|슬관절|반월상|반달연골).")
                    if q.head_groups:
                        hint.append("diagnosis(신청 상병) 조건을 keywords 로 옮기면 본문 언급까지 찾습니다.")
                notes.append(" ".join(hint))
        else:
            total, items, partial, scanned = _search_remote(q, page, size)
            if partial:
                notes.append(f"※ 조건에 맞는 후보가 많아 앞쪽 {scanned:,}건만 훑었습니다. 결과가 더 있을 수 있으니 "
                             f"낱말을 더 구체적으로 하거나 분류 조건을 더해 주세요.")
            if not items:
                notes.append("검색 결과가 없습니다.")
            notes.append(f"※ {c['name']} 보관본을 아직 다 받지 않아 공단 서버 검색으로 대신했습니다. 이 방식은 띄어쓰기를 "
                         f"구분하고('형틀목수' ≠ '형틀 목수') 후보를 {SCAN_LIMIT:,}건까지만 훑습니다.")
    except ComwelApiError as exc:
        return f"조회 실패: {exc}"

    cond = ", ".join(f"{k} {v}" for k, v in (
        ("검색어", keywords.strip()), ("신청 상병", diagnosis.strip()), (c["title_param"], q.title),
        (c["kinda"], q.kinda), (c["kindc"], q.kindc), (c["kindb"], q.kindb),
        ("연도", f"{q.year_from or ''}~{q.year_to or ''}" if q.year_from or q.year_to else "")) if v)
    head = [f"## {c['name']} 검색 결과: 총 {total:,}건 (조건: {cond or '없음'}) — {page}쪽", *notes]
    start = (page - 1) * size
    terms = flat(groups)
    body = [_fmt_case(svc, start + i + 1, r, terms) for i, r in enumerate(items)]
    tail = [f"\n{c['source']}{', PC 보관본' if info else ''}", _archive_status(svc),
            f"원문 인용 전에는 verify_quote(source='{c['verify_name']}', ...)로 대조하세요."]
    if svc == "jilbyeong":
        tail.append("판정일은 목록에 없습니다(사건번호의 연도는 판정번호 연도). 공식 판정번호·판정일은 get_disease_ruling 으로 확인하세요.")
    if svc == "simsa":
        tail.append("※ 공개 심사결정서는 2017년 접수 사건 중 일부 구간(사건번호 20170006001~20170009097, 3,000건)뿐입니다. "
                    "2018년 이후 사건은 없으니 최근 경향으로 일반화하지 마세요. "
                    "최근 사례는 공단 홈페이지 [실무자료]의 연도별 「심사결정사례집」(PDF)에서 확인할 수 있습니다.")
    if _update_notice():
        tail.append(_update_notice())
    return "\n\n".join(["\n".join(head), *body, "\n".join(tail)])


def _get_case(svc: str, case_number: str) -> str:
    """보관된 결정서 전문."""
    c = CASES[svc]
    row = _store.get_case(svc, case_number)
    if not row:
        if _store.archive_info(svc):
            return (f"{c['number']} {case_number} {c['name']}가 보관본에 없습니다. 번호를 다시 확인하거나 "
                    f"{c['search_tool']} 로 찾아 주세요(번호를 짐작해 넣지 말 것).")
        return (f"{c['number']} {case_number} {c['name']}가 보관본에 없습니다. {_archive_status(svc)} "
                f"그때까지는 {c['search_tool']} 로 먼저 검색한 것만 열 수 있습니다.")
    site_lines: list[str] = []
    if svc == "jilbyeong":
        meta, site_error = _jil_site_meta(row["accnum"])
        if meta:
            site_lines = [f"- 공식 판정번호: {meta.get('official_no') or '확인 필요'} | 판정일: {meta.get('decided_on') or '확인 필요'}"
                          f" (근로복지공단 공개 사이트 확인)",
                          f"- 공단 화면: {meta.get('url')}"]
        else:
            site_lines = [f"- 판정번호·판정일: 공단 공개 사이트에서 확인하지 못함(확인 필요){_why(site_error)}"]
    else:
        site_lines = ["- 결정일: 공개 사이트가 없어 확인 불가(본문에 적힌 날짜만 사용)"]
    return "\n".join([
        f"## {c['name']} 전문 — {c['number']} {row['accnum']}",
        f"- {c['kinda']}: {row['kinda']} | {c['kindc']}: {row['kindc']} | "
        f"{c['kindb']}: {row['kindb']} | {c['title']}: {row['title']}",
        *site_lines,
        f"- 받은 시각: {row['fetched_at']}",
        "",
        row["content"],
        "",
        c["source"],
        "근거자료 PDF가 필요하면 save_pdf 로 저장할 수 있습니다.",
    ])


def _site_meta(kind: str, key: str, loader) -> tuple[dict | None, str]:
    """공단 공개 사이트 정보(한 번 받으면 보관). (정보, 접속 오류 문구)를 돌려준다.

    정보가 None 이고 오류 문구가 비어 있으면 '사이트에 그 번호가 없음', 오류 문구가 있으면 '접속하지 못함'이다.
    """
    cached = _store.get_site_meta(kind, key)
    if cached:
        return cached, ""
    try:
        meta = loader()
    except SiteUnavailable as exc:
        return None, str(exc)
    if meta:
        _store.set_site_meta(kind, key, meta)
    return meta, ""


def _jil_site_meta(case_number: str) -> tuple[dict | None, str]:
    """질병판정서 판정번호·판정일."""
    return _site_meta("판정서", case_number, lambda: pdf_export.jil_meta(case_number))


def _pan_site_meta(case_number: str, court: str) -> tuple[dict | None, str]:
    """판례 재판부·선고일."""
    return _site_meta("판례", f"{case_number}_{court}", lambda: pdf_export.pan_meta(case_number, court))


def _why(site_error: str) -> str:
    """사이트 접속 오류가 있었으면 그 사유를 덧붙인다."""
    return f" — {site_error}. 잠시 뒤 다시 시도해 주세요" if site_error else ""


def _find_case_for_quote(svc: str, case_number: str, quote: str) -> dict[str, str] | None:
    """보관본에 없는 결정서를 인용문 속 낱말로 공단 서버에서 찾아 온다."""
    tokens = sorted({t for t in quote.split() if len(t) >= 4}, key=len, reverse=True)[:3]
    target = compact(case_number)
    for tok in tokens:
        page = 1
        while page <= 3:
            total, items = _client.case_page(svc, page, SCAN_PAGE, cq=tok)
            for r in items:
                if r.get("accnum") == target:
                    _store.save_cases(svc, [r])
                    return r
            if page * SCAN_PAGE >= total:
                break
            page += 1
    return None


# ── 질병판정서 ─────────────────────────────────────────────
KEYWORD_HELP = ("띄어 쓴 낱말은 모두 포함(그리고), 낱말|낱말 은 그중 하나만 있으면 됨(또는), \"구절\"은 한 덩어리, "
                "-낱말은 제외. 띄어쓰기 차이는 무시('형틀 목수' = '형틀목수')")


@_tool("질병판정서 검색")
def search_disease_rulings(
    keywords: Annotated[str, Field(description="본문 전체에서 찾을 말. " + KEYWORD_HELP + ". 같은 뜻의 다른 말을 | 로 묶어 넓힐 것. 예: 형틀목수|형틀목공|거푸집 쪼그려 -흡연. 직종·작업·유해요인처럼 본문 어디에 있어도 되는 말에 쓴다")] = "",
    diagnosis: Annotated[str, Field(description="신청 상병(주문에 적힌 상병명)에 있어야 하는 말. 문법은 keywords 와 같다. 특정 부위·질병 사건만 찾을 때 쓴다(본문에 스친 언급은 빼 줌). 예: 무릎|슬관절|반월상|반달연골 / 회전근개 / 폐암|폐의 악성")] = "",
    industry: Annotated[str, Field(description="산재보험 사업종류 이름(일부만 써도 됨). 사업장 이름이 아님. 예: 음식 및 숙박업, 국가 및 지방자치단체의 사업(학교급식 등), 건축건설공사, 보건 및 사회복지사업, 도.소매. 학교·병원 같은 사업장 성격은 keywords로 찾을 것")] = "",
    result: Annotated[str, Field(description="심의결과(정확히). 인정·불인정·일부인정·변경인정·보류·판정위이송. 비워 두면 결과 머리에 심의결과별 건수가 함께 나온다")] = "",
    disease: Annotated[str, Field(description="질병구분(정확히). list_codes(source='판정서')로 확인. 예: 악성신생물(직업성 암 포함)")] = "",
    job_type: Annotated[str, Field(description="직종유형(정확히). list_codes(source='판정서')로 확인. 예: 주방장 및 조리사. 분류가 거칠고 빈칸이 많으니 직종은 keywords 로 찾는 편이 낫다")] = "",
    year_from: Annotated[int, Field(description="판정번호 연도 시작(예: 2020). 0이면 제한 없음. 판정일 연도와 1년쯤 다를 수 있음")] = 0,
    year_to: Annotated[int, Field(description="판정번호 연도 끝(예: 2021). 0이면 제한 없음")] = 0,
    page: Annotated[int, Field(description="쪽 번호(1부터)")] = 1,
    size: Annotated[int, Field(description="한 쪽에 보일 건수(최대 50)")] = 10,
) -> str:
    """근로복지공단 업무상질병판정위원회 질병판정서(약 6만 건)를 PC 보관본에서 검색한다.

    결과 머리에 같은 조건의 심의결과별 건수(인정·불인정 등)가 나오고, 건마다 판정위 사건번호·심의결과·질병구분·직종·
    업종(산재보험 사업종류)·주문(신청 상병과 판정)·검색어 주변 원문 발췌를 판정번호 연도 최신순으로 보여 준다.
    사용자가 평소 말로 물으면(예: '형틀목수 무릎 산재') 같은 뜻의 다른 말로 넓혀서
    keywords="형틀목수|형틀목공|거푸집", diagnosis="무릎|슬관절|반월상|반달연골" 처럼 검색한다.
    전문은 get_disease_ruling, 인용 전 대조는 verify_quote 로 한다.
    ※ 검색 결과에는 판정일이 없다. 공식 판정번호·판정일은 get_disease_ruling 이 공단 공개 사이트에서 확인해 보여 준다.
    """
    return _search_cases("jilbyeong", keywords, industry,
                         {"kinda": result, "kindb": job_type, "kindc": disease}, page, size,
                         diagnosis=diagnosis, year_from=year_from, year_to=year_to)


@_tool("질병판정서 전문 보기")
def get_disease_ruling(
    case_number: Annotated[str, Field(description="판정위 사건번호(검색 결과에 나온 번호 그대로). 예: 240020210001542")],
) -> str:
    """질병판정서 전문을 PC 보관본에서 보여 주고, 공식 판정번호·판정일을 공단 공개 사이트에서 확인해 덧붙인다."""
    return _get_case("jilbyeong", case_number)


# ── 심사결정서 ─────────────────────────────────────────────
@_tool("심사결정서 검색")
def search_review_decisions(
    keywords: Annotated[str, Field(description="본문 전체에서 찾을 말. " + KEYWORD_HELP + ". 예: 출퇴근|통근 교통사고")] = "",
    case_name: Annotated[str, Field(description="사건명 일부. 예: 요양급여, 유족급여, 장해등급, 휴업급여, 평균임금")] = "",
    result: Annotated[str, Field(description="심사결과(정확히). 기각·취소·일부취소·각하·취하 (취소 = 청구인 주장 인정). 비워 두면 결과 머리에 심사결과별 건수가 함께 나온다")] = "",
    claim_type: Annotated[str, Field(description="청구유형(정확히). list_codes(source='심사결정서')로 확인. 예: 최초요양, 유족급여, 장해급여지급, 휴업급여, 평균임금, 추가상병, 재요양")] = "",
    issue: Annotated[str, Field(description="쟁점유형(정확히). 근로자 여부 / 근무력·작업력 인정여부(근골격계, 질병) / 법리해석 / 사실관계(근로자, 적용관계 제외) / 업무상 과로 및 스트레스 인정여부(뇌·심혈관계) / 의학적 판단차이(과로·스트레스, 근무·작업력 판단 제외) / 적용관계")] = "",
    page: Annotated[int, Field(description="쪽 번호(1부터)")] = 1,
    size: Annotated[int, Field(description="한 쪽에 보일 건수(최대 50)")] = 10,
) -> str:
    """근로복지공단 산재보험 심사청구 결정서(공개 3,000건)를 PC 보관본에서 검색한다.

    심사청구는 공단 처분(요양·유족·장해 등 불승인)에 대한 소송 전 불복 절차다.
    결과 머리에 같은 조건의 심사결과별 건수가 나오고, 건마다 심사사건번호·심사결과·쟁점유형·청구유형·사건명·주문과
    검색어 주변 원문 발췌를 보여 준다. 전문은 get_review_decision, 인용 전 대조는 verify_quote(source='심사결정서') 로 한다.
    ※ 공개분은 2017년 접수 사건 중 사건번호 20170006001~20170009097 구간의 3,000건뿐이다. 2018년 이후 사건은 없다(최근 경향으로 일반화 금지).
    ※ 결정일 칸이 없다(본문에 적힌 날짜만 쓸 것). 다음 단계인 재심사 재결은 korean-law MCP(domain='iaciac')에서 찾는다.
    """
    return _search_cases("simsa", keywords, case_name,
                         {"kinda": result, "kindb": claim_type, "kindc": issue}, page, size)


@_tool("심사결정서 전문 보기")
def get_review_decision(
    case_number: Annotated[str, Field(description="심사사건번호(검색 결과에 나온 번호 그대로). 예: 20170006029")],
) -> str:
    """심사결정서 전문을 PC 보관본에서 보여 준다."""
    return _get_case("simsa", case_number)


# ── 산재 판례 ─────────────────────────────────────────────
def _fmt_precedent(no: int, r: dict[str, str], terms: list[str]) -> str:
    """판례 한 건을 목록 형식으로."""
    lines = [
        f"### {no}. {r['courtname']} {r['accnum']} {r['title']}",
        f"- 판결결과: {r['kinda']} | 사건유형: {r['kindb']} | 구분: {r['kindc']}",
    ]
    for s in snippets(r["content"], terms):
        lines.append(f"- 발췌: {s}")
    return "\n".join(lines)


def _precedent_status() -> str:
    """판례 보관본 상태(기준일 + 자동 갱신 상태)."""
    info = _store.get_meta("precedent_sync")
    if not info or _store.precedent_count() == 0:
        if auto_update.lock_for(_store).is_locked():
            return "판례 보관본을 처음 받는 중입니다(몇 분). 잠시 뒤 다시 검색해 주세요."
        return "판례 보관본이 아직 없습니다. 다음에 Claude를 켤 때 자동으로 받습니다(지금 받으려면 update_precedents)."
    return (f"판례 보관본 기준: {info['at']} 내려받음, {info['count']:,}건\n"
            f"{auto_update.status_text(_store)}")


@_tool("산재 판례 검색")
def search_precedents(
    keywords: Annotated[str, Field(description="판결문 본문에서 찾을 말. " + KEYWORD_HELP + ". 같은 뜻의 다른 말을 | 로 묶어 넓힐 것. 예: 조리흄|조리 폐암|폐의 악성")] = "",
    result: Annotated[str, Field(description="판결결과(정확히). 기각·취소·일부취소·일부기각·각하·취하·파기환송")] = "",
    case_type: Annotated[str, Field(description="사건유형(정확히). 요양·유족·장해·휴업·평균임금·재요양·보험료 등")] = "",
    category: Annotated[str, Field(description="사고/질병 구분(정확히). 업무상질병·업무상사고·교통사고·퇴직후진단 등")] = "",
    court: Annotated[str, Field(description="법원명 일부. 예: 대법원, 서울행정법원, 부산고등법원")] = "",
    title: Annotated[str, Field(description="사건명 일부. 예: 요양불승인, 유족급여")] = "",
    page: Annotated[int, Field(description="쪽 번호(1부터)")] = 1,
    size: Annotated[int, Field(description="한 쪽에 보일 건수(최대 50)")] = 10,
) -> str:
    """근로복지공단 산재 판례 판결문을 PC 보관본에서 검색한다.

    결과마다 법원·사건번호·사건명·판결결과와 검색어 주변 원문 발췌를 보여 준다.
    ※ 판결결과는 '근로복지공단 처분에 대한' 결과다(기각 = 대개 근로자 패소, 취소 = 대개 근로자 승소).
      단, 사업주가 원고로 공단의 승인을 다툰 사건(사건명 '요양결정처분취소' 등, 근로자는 피고보조참가인)은 '취소'가 근로자 패소다.
      판결 의미를 말하기 전에 원고가 누구인지 전문에서 확인할 것.
    ※ 검색 결과에는 선고일이 없다. 재판부·선고일은 get_precedent 가 공단 공개 사이트에서 확인해 보여 준다.
    """
    if _store.precedent_count() == 0:
        return _precedent_status()
    size, page = _clamp(size, page)
    groups, excludes = parse_query(keywords)
    total, rows = _store.search_precedents(
        groups, excludes, kinda=result.strip(), kindb=case_type.strip(), kindc=category.strip(),
        court=court.strip(), title=title.strip(), offset=(page - 1) * size, limit=size)
    cond = ", ".join(f"{k} {v}" for k, v in (
        ("검색어", keywords), ("판결결과", result), ("사건유형", case_type),
        ("구분", category), ("법원", court), ("사건명", title)) if v)
    head = f"## 산재 판례 검색 결과: 총 {total:,}건 (조건: {cond or '없음'}) — {page}쪽"
    body = [_fmt_precedent((page - 1) * size + i + 1, dict(r), flat(groups)) for i, r in enumerate(rows)]
    if not rows:
        body = ["검색 결과가 없습니다."]
    tail = f"\n{SOURCE_PAN}\n{_precedent_status()}\n선고일은 get_precedent 로 확인하세요(짐작 금지). 인용 전 verify_quote(source='판례', ...)로 대조하세요."
    if _update_notice():
        tail += "\n" + _update_notice()
    return "\n\n".join([head, *body, tail])


@_tool("판결문 전문 보기")
def get_precedent(
    case_number: Annotated[str, Field(description="사건번호(검색 결과에 나온 그대로). 예: (창원)2018누10708, 2019두12345")],
) -> str:
    """산재 판례 판결문 전문을 보여 준다(같은 사건번호가 여럿이면 모두)."""
    if _store.precedent_count() == 0:
        return _precedent_status()
    rows = _store.get_precedents(case_number)
    if not rows:
        return f"사건번호 {case_number} 판결문이 보관본에 없습니다. search_precedents 로 찾아 주세요."
    parts = []
    for r in rows:
        meta, site_error = _pan_site_meta(r["accnum"], r["courtname"])
        if meta:
            site = (f"- 재판부: {meta.get('division') or '확인 필요'} | 판결선고: {meta.get('decided_on') or '확인 필요'}"
                    f" | 변론종결: {meta.get('closed_on') or '-'} (근로복지공단 공개 사이트 확인)\n- 공단 화면: {meta.get('url')}")
        else:
            site = f"- 선고일: 공단 공개 사이트에서 확인하지 못함(확인 필요){_why(site_error)}"
        parts.append("\n".join([
            f"## {r['courtname']} {r['accnum']} {r['title']}",
            f"- 판결결과: {r['kinda']} | 사건유형: {r['kindb']} | 구분: {r['kindc']}",
            site,
            "",
            r["content"] if len(compact(r["content"])) >= 50
            else f"(판결문 본문이 공개되지 않았습니다 — 취하 등으로 판결문이 없는 사건일 수 있음)\n{r['content']}",
        ]))
    parts.append(f"{SOURCE_PAN}\n{_precedent_status()}")
    return "\n\n---\n\n".join(parts)


# ── 인용 대조·분류·갱신 ─────────────────────────────────────
@_tool("인용문 원문 대조")
def verify_quote(
    source: Annotated[Literal["판례", "판정서", "심사결정서"], Field(description="'판례', '판정서'(질병판정서), '심사결정서' 중 하나")],
    case_number: Annotated[str, Field(description="사건번호(판례) / 판정위 사건번호(판정서) / 심사사건번호(심사결정서)")],
    quote: Annotated[str, Field(description="인용하려는 문장(원문 그대로). 공백·줄바꿈 차이는 무시하고 나머지 글자는 모두 대조")],
) -> str:
    """인용하려는 문장이 해당 판결문·판정서·심사결정서 원문에 글자 그대로 있는지 대조한다. 일치할 때만 인용할 것."""
    try:
        if source == "판례":
            if _store.precedent_count() == 0:
                return _precedent_status()
            docs = [(f"{r['courtname']} {r['accnum']}", r["content"]) for r in _store.get_precedents(case_number)]
        else:
            svc = VERIFY_SOURCES[source]
            label = CASES[svc]["number"]
            row = _store.get_case(svc, case_number)
            if row:
                docs = [(f"{label} {row['accnum']}", row["content"])]
            else:
                found = _find_case_for_quote(svc, case_number, quote)
                docs = [(f"{label} {found['accnum']}", found["noncontent"])] if found else []
    except ComwelApiError as exc:
        return f"대조 실패: {exc}"
    if not docs:
        return f"[확인 불가] {source} {case_number} 원문을 찾지 못했습니다. 사건번호를 확인해 주세요. 확인 전에는 인용하지 마세요."

    return "\n".join(f"{label}: {verify_message(text, quote)}" for label, text in docs)


def verify_message(text: str, quote: str) -> str:
    """인용 대조 결과를 사람이 읽는 문장으로 바꾼다."""
    r = check_quote(text, quote)
    if r.get("matched"):
        return f"[일치] 원문과 글자 그대로 같습니다(공백 차이만 무시). 원문 위치: …{r['context']}…"
    if "reason" in r:
        return f"[불일치] {r['reason']}"
    if r.get("near"):
        return (f"[불일치 — 문장부호 모양만 다름] 글자는 같지만 따옴표·가운뎃점·줄표 같은 문장부호의 모양이 원문과 다릅니다. "
                f"원문 표기: 「{r['original']}」 — 이 표기 그대로 인용하세요.")
    return (f"[불일치] 인용문 {r['quote_length']}자 중 앞 {r['matched_prefix']}자(공백 제외)까지만 원문과 같고, "
            f"'{r['mismatch_at']}' 부분부터 다릅니다. 이 문장은 인용하지 말고 원문을 다시 확인하세요.")


def _codes_with_counts(svc: str, kind: str) -> list[str]:
    """(보관본이 없을 때) 공단 서버에서 받은 분류 값과 건수(하루 동안 보관)."""
    codes = _store.cached_codes(f"{svc}_{kind}", lambda: _client.case_codes(svc, kind))
    return _store.cached_codes(
        f"{svc}_{kind}_counts", lambda: [f"{v} {_client.case_count(svc, **{kind: v}):,}" for v in codes])


def _archive_codes(svc: str, col: str) -> list[str]:
    """보관본 기준 분류 값과 건수."""
    return [f"{v if v not in (None, '') else '(빈칸)'} {n:,}" for v, n in _store.code_counts(svc, col)]


@_tool("분류 값 목록")
def list_codes(
    source: Annotated[Literal["판례", "판정서", "심사결정서"], Field(description="'판례', '판정서'(질병판정서), '심사결정서' 중 하나")],
) -> str:
    """검색 조건에 넣을 분류 값과 건수를 보여 준다."""
    try:
        if source == "판례":
            if _store.precedent_count() == 0:
                return _precedent_status()
            lines = ["## 산재 판례 분류 값(PC 보관본 기준 건수)"]
            for col, name in (("kinda", "판결결과(result)"), ("kindb", "사건유형(case_type)"),
                              ("kindc", "사고/질병 구분(category)")):
                rows = _store.db.execute(
                    f"SELECT {col} v, COUNT(*) n FROM precedent GROUP BY {col} ORDER BY n DESC").fetchall()
                lines.append(f"\n### {name}\n" + ", ".join(f"{r['v'] or '(빈칸)'} {r['n']:,}" for r in rows))
            lines.append(f"\n{_precedent_status()}")
            return "\n".join(lines)

        svc = VERIFY_SOURCES[source]
        local = bool(_store.archive_info(svc))
        codes = (lambda kind: _archive_codes(svc, kind)) if local else (lambda kind: _codes_with_counts(svc, kind))
        if source == "심사결정서":
            lines = ["## 심사결정서 분류 값 — 건수 (공개 3,000건: 2017년 접수 사건 중 사건번호 20170006001~20170009097 구간)"]
            for kind, name in (("kinda", "심사결과(result)"), ("kindc", "쟁점유형(issue)"),
                               ("kindb", "청구유형(claim_type)")):
                lines.append(f"\n### {name}\n" + "\n".join(f"- {c}" for c in codes(kind)))
            lines.append(f"\n{_archive_status(svc)}")
            return "\n".join(lines)

        lines = ["## 질병판정서 분류 값 — 건수"]
        if local:
            lines.append("\n### 심의결과(result)\n" + ", ".join(codes("kinda")))
            lines.append("\n### 질병구분(disease)\n" + "\n".join(f"- {c}" for c in codes("kindc")))
            lines.append("\n### 판정번호 연도(year_from·year_to)\n" + ", ".join(codes("year")))
            jobs = codes("kindb")
            lines.append(f"\n### 직종유형(job_type) — {len(jobs)}개\n" + ", ".join(jobs))
        else:
            results = _store.cached_codes("jilbyeong_kinda", lambda: _client.case_codes("jilbyeong", "kinda"))
            lines.append("\n### 심의결과(result)\n" + ", ".join(results))
            lines.append("\n### 질병구분(disease)\n" + "\n".join(f"- {c}" for c in codes("kindc")))
            jobs = _store.cached_codes("jilbyeong_kindb", lambda: _client.case_codes("jilbyeong", "kindb"))
            lines.append(f"\n### 직종유형(job_type) — {len(jobs)}개\n" + ", ".join(jobs))
        lines.append("\n※ 공개 판정서에는 정신질환·자해(자살) 사건이 거의 없습니다.")
        lines.append(_archive_status(svc))
        return "\n".join(lines)
    except ComwelApiError as exc:
        return f"조회 실패: {exc}"


def _save_jil_pdf(no: str, folder) -> str:
    """질병판정서 1건 저장. 결과 한 줄."""
    row = _store.get_case("jilbyeong", no)
    meta, site_error = _jil_site_meta(no)
    if site_error:
        raise SiteUnavailable(f"{site_error}. 공단 사이트가 열리는지 확인한 뒤 다시 시도해 주세요.")
    kinda = row["kinda"] if row else ""
    disease = pdf_export.first_disease(row["content"][:600]) if row else ""
    if meta:
        stem = pdf_export.safe_name("질병판정서", meta.get("official_no") or no, kinda, disease)
        path = pdf_export.unique_path(folder, stem)
        _, print_url = pdf_export.jil_urls(no)
        pdf_export.print_to_pdf(print_url, path)
        ok = pdf_export.pdf_contains(path, meta.get("official_no") or "업무상질병판정서")
        if ok is False:
            path.unlink(missing_ok=True)
            raise PdfError("출력된 PDF에서 판정번호를 확인하지 못해 저장을 취소했습니다(공단 화면 구조 변경 가능).")
        return (f"[공단 화면 출력] {path}\n   판정번호 {meta.get('official_no')} · 판정일 {meta.get('decided_on')} · "
                f"원본 {meta.get('url')}")
    if not row:
        raise PdfError("공단 사이트에서도, 보관본에서도 찾지 못했습니다. 판정위 사건번호를 확인하거나 search_disease_rulings 로 먼저 검색해 주세요.")
    stem = pdf_export.safe_name("질병판정서", no, kinda, disease, "원문출력본")
    path = pdf_export.unique_path(folder, stem)
    when = pdf_export.now_text()
    pdf_export.text_pdf(
        "업무상질병판정서(원문 출력본)",
        [("판정위 사건번호", no), ("심의결과", row["kinda"]), ("질병구분", row["kindc"]), ("직종", row["kindb"]),
         ("업종", row["title"]), ("판정일", "공단 공개 사이트에서 확인하지 못함"),
         ("출처", "근로복지공단 「질병판정서 조회 서비스」(공공데이터포털 OpenAPI)"), ("출력 일시", when)],
        row["content"], path, f"질병판정서 {no} · 공공데이터 원문 출력본 · 출력 {when}")
    return f"[원문 출력본 — 공단 사이트에서 찾지 못함] {path}"


def _save_pan_pdfs(no: str, court: str, folder) -> list[str]:
    """판례 저장(같은 번호가 여러 법원이면 모두, court 를 주면 그 법원만)."""
    rows = [r for r in _store.get_precedents(no) if not court or court.strip() in r["courtname"]]
    if not rows:
        raise PdfError("판례 보관본에서 찾지 못했습니다. search_precedents 로 사건번호와 법원명을 확인해 주세요.")
    out = []
    for r in rows:
        meta, site_error = _pan_site_meta(r["accnum"], r["courtname"])
        if site_error:
            raise SiteUnavailable(f"{site_error}. 공단 사이트가 열리는지 확인한 뒤 다시 시도해 주세요.")
        if meta:
            stem = pdf_export.safe_name("판례", r["courtname"], r["accnum"], r["kinda"], r["title"])
            path = pdf_export.unique_path(folder, stem)
            _, print_url = pdf_export.pan_urls(r["accnum"], r["courtname"])
            pdf_export.print_to_pdf(print_url, path)
            ok = pdf_export.pdf_contains(path, r["accnum"].replace("(", "").split(")")[-1])
            if ok is False:
                path.unlink(missing_ok=True)
                raise PdfError("출력된 PDF에서 사건번호를 확인하지 못해 저장을 취소했습니다(공단 화면 구조 변경 가능).")
            out.append(f"[공단 화면 출력] {path}\n   {meta.get('division')} · 판결선고 {meta.get('decided_on')} · 원본 {meta.get('url')}")
        else:
            stem = pdf_export.safe_name("판례", r["courtname"], r["accnum"], r["kinda"], r["title"], "원문출력본")
            path = pdf_export.unique_path(folder, stem)
            when = pdf_export.now_text()
            pdf_export.text_pdf(
                f"{r['courtname']} {r['accnum']} 판결(원문 출력본)",
                [("법원", r["courtname"]), ("사건번호", r["accnum"]), ("사건명", r["title"]), ("판결결과", r["kinda"]),
                 ("선고일", "공단 공개 사이트에서 확인하지 못함"),
                 ("출처", "근로복지공단 「산재보험 판례 판결문 조회 서비스」(공공데이터포털 OpenAPI)"), ("출력 일시", when)],
                r["content"], path, f"{r['courtname']} {r['accnum']} · 공공데이터 원문 출력본 · 출력 {when}")
            out.append(f"[원문 출력본 — 공단 사이트에서 찾지 못함] {path}")
        pdf_export.pause()
    return out


def _save_simsa_pdf(no: str, folder) -> str:
    """심사결정서 1건 원문 출력본."""
    row = _store.get_case("simsa", no)
    if not row:
        raise PdfError("보관본에 없습니다. 심사사건번호를 확인하거나 search_review_decisions 로 찾아 주세요.")
    stem = pdf_export.safe_name("심사결정서", no, row["kinda"], row["title"], "원문출력본")
    path = pdf_export.unique_path(folder, stem)
    when = pdf_export.now_text()
    pdf_export.text_pdf(
        "산재보험 심사결정서(원문 출력본)",
        [("심사사건번호", no), ("심사결과", row["kinda"]), ("청구유형", row["kindb"]), ("쟁점유형", row["kindc"]),
         ("사건명", row["title"]), ("결정일", "공개 자료에 없음(본문에 적힌 날짜 참고)"),
         ("출처", "근로복지공단 「심사결정서 조회 서비스」(공공데이터포털 OpenAPI)"), ("출력 일시", when)],
        row["content"], path, f"심사결정서 {no} · 공공데이터 원문 출력본 · 출력 {when}")
    return f"[원문 출력본] {path}"


@_tool("근거자료 PDF 저장", read_only=False)
def save_pdf(
    source: Annotated[Literal["판정서", "판례", "심사결정서"], Field(description="'판정서'(질병판정서), '판례', '심사결정서' 중 하나")],
    case_numbers: Annotated[list[str], Field(description="저장할 사건번호 목록(최대 20건). 판정서는 판정위 사건번호, 판례는 사건번호, 심사결정서는 심사사건번호")],
    folder: Annotated[str, Field(description="저장할 폴더의 전체 경로(예: 사건 폴더). 비우면 내 문서\\comwel_PDF")] = "",
    court: Annotated[str, Field(description="판례만: 같은 사건번호가 여러 법원에 있을 때 법원명 일부(예: 서울행정법원). 비우면 모두 저장")] = "",
) -> str:
    """판정서·판결문·심사결정서를 사건 근거자료용 PDF로 저장한다.

    - 질병판정서·판례: 근로복지공단 공개 사이트의 [프린트] 화면을 그대로 PDF로 저장(공단 양식, 공식 판정번호·판정일/선고일 포함,
      모든 쪽 아래에 출력 일시·원본 주소·쪽 번호 자동 표기). PC의 Edge 또는 Chrome을 화면 없이 실행해 인쇄한다.
    - 심사결정서: 공개 화면이 없어 API 원문을 그대로 옮긴 '원문 출력본'으로 저장.
    - 공단 사이트에서 찾지 못하면 보관본의 API 원문으로 '원문 출력본'을 만든다(파일 이름에 '원문출력본' 표시).
    ※ 공단이 발급한 공식 문서(정본·등본)가 아니라 공개 자료 출력본이다. 사용자에게 이 점을 알릴 것.
    """
    nos = [n.strip() for n in case_numbers if n and n.strip()]
    if not nos:
        return "저장할 사건번호를 넣어 주세요."
    if len(nos) > MAX_PDF:
        return f"한 번에 최대 {MAX_PDF}건까지 저장합니다(공단 사이트 부담 방지). 나눠서 요청해 주세요."
    folder_path = pdf_export.resolve_folder(folder)
    try:
        folder_path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return f"저장 폴더를 만들 수 없습니다: {folder_path} ({exc})"
    lines = [f"## PDF 저장 결과 — {source} {len(nos)}건 → {folder_path}"]
    ok_count = 0
    for i, no in enumerate(nos):
        try:
            if source == "판정서":
                lines.append(f"- {no}: {_save_jil_pdf(no, folder_path)}")
                ok_count += 1
            elif source == "판례":
                for line in _save_pan_pdfs(no, court, folder_path):
                    lines.append(f"- {no}: {line}")
                    ok_count += 1
            else:
                lines.append(f"- {no}: {_save_simsa_pdf(no, folder_path)}")
                ok_count += 1
        except BrowserNotFound as exc:   # 남은 건도 모두 실패하므로 멈춘다
            lines.append(f"- {no}: [실패] {exc}")
            break
        except PdfError as exc:
            lines.append(f"- {no}: [실패] {exc}")
        if source != "판례" and i < len(nos) - 1:
            pdf_export.pause()
    lines.append(f"\n저장 {ok_count}건.")
    lines.append("※ 공단이 발급한 공식 문서가 아니라 공개 자료 출력본입니다. 공단 화면 출력본은 모든 쪽 아래에 출력 일시·원본 주소가 찍혀 있습니다.")
    lines.append("※ 브라우저를 찾지 못하면: 공단 화면 주소를 열어 [프린트] → 'PDF로 저장'으로 직접 저장할 수 있습니다.")
    return "\n".join(lines)


@_tool("comwel 새 버전 확인")
def check_update() -> str:
    """comwel 프로그램의 새 버전이 있는지 GitHub에서 지금 확인하고, 바뀐 내용과 설치 방법을 보여 준다(설치는 하지 않음).

    설치는 사용자가 원할 때 저장소의 INSTALL_FOR_CLAUDE.md 업데이트 절차로 한다.
    """
    update_check.check(_store, force=True)
    return "## comwel 버전 확인\n" + update_check.status_text(_store)


UPDATE_SOURCES = {"판례": "precedent", "판정서": "jilbyeong", "심사결정서": "simsa"}


def _archive_count(name: str) -> int:
    """보관본 건수."""
    return _store.precedent_count() if name == "precedent" else _store.case_count(name)


def _sync_now(name: str, lock: auto_update.FileLock) -> str:
    """보관본 하나를 지금 받는다(잠금은 끝나면 푼다). 결과 한 줄."""
    label = LABELS[name]
    try:
        before = _archive_count(name)
        info = sync_one(_client, Store(_store.path), name, heartbeat=lock.touch)   # 검색이 쓰는 연결과 따로 연다
        auto_update.record(_store, datetime.now(), "sync", f"[{label}] 수동 갱신 → {info['count']:,}건")
        return f"{label} 보관본 갱신 완료: {info['count']:,}건 (이전 {before:,}건, {info['at']})"
    except ComwelApiError as exc:
        auto_update.record(_store, datetime.now(), "error", f"[{label}] 수동 갱신 실패(기존 보관본 유지): {exc}")
        return f"갱신 실패(기존 보관본 유지): {exc}"
    finally:
        lock.release()


@_tool("보관본 지금 갱신", read_only=False)
def update_precedents(
    source: Annotated[Literal["판례", "판정서", "심사결정서"], Field(description="다시 받을 보관본. '판례'(기본), '판정서'(질병판정서), '심사결정서'")] = "판례",
) -> str:
    """PC 보관본 하나를 지금 바로 공단 서버의 최신 자료로 통째로 새로 받는다.

    평소에는 필요 없다 — Claude를 켤 때 7일마다 자동으로 확인하고, 바뀌었으면(또는 30일마다) 자동으로 다시 받는다.
    판례(1~2분)·심사결정서(10초쯤)는 끝날 때까지 기다렸다가 결과를 돌려준다.
    판정서는 4분 안팎이 걸려 뒤에서 받기 시작하고 바로 돌아온다. 결과는 precedent_update_log 로 확인한다.
    """
    name = UPDATE_SOURCES[source]
    lock = auto_update.lock_for(_store)
    if not lock.acquire():
        return "자동 갱신이 이미 진행 중입니다(몇 분). 그동안 검색은 계속됩니다. 결과는 precedent_update_log 로 확인하세요."
    if name != "jilbyeong":
        return _sync_now(name, lock)
    threading.Thread(target=_sync_now, args=(name, lock), name="comwel-manual-sync", daemon=True).start()
    return ("질병판정서 보관본을 뒤에서 받기 시작했습니다(4분 안팎). 받는 동안에도 검색은 계속됩니다. "
            "끝났는지는 precedent_update_log 로 확인하세요.")


@_tool("보관본 갱신 기록")
def precedent_update_log() -> str:
    """보관본(판례·질병판정서·심사결정서)의 현재 상태와 자동 갱신 기록(최근 30건)을 보여 준다."""
    history = _store.get_meta("precedent_check_log", [])
    lines = ["## 보관본 상태와 갱신 기록", _precedent_status(),
             _archive_status("jilbyeong"), _archive_status("simsa"), ""]
    if not history:
        lines.append("아직 자동 확인 기록이 없습니다.")
    for h in reversed(history):
        lines.append(f"- {h.get('at')} | {h.get('action')} | {h.get('reason')}")
    lines.append("\n(action: sync=다시 받음, none=확인만 함(변경 없음), error=실패 후 기존 보관본 유지)")
    return "\n".join(lines)


if __name__ == "__main__":
    auto_update.start_background(_store.path)
    update_check.start_background(_store.path)
    mcp.run()
