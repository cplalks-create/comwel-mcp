# -*- coding: utf-8 -*-
"""서버 도구 테스트(가짜 공단 API·임시 DB, 인터넷 불필요)."""
import os
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

# server 모듈은 불러올 때 보관본을 연다. 실제 보관본을 건드리지 않도록 임시 폴더를 먼저 지정한다.
os.environ["COMWEL_MCP_DATA"] = tempfile.mkdtemp(prefix="comwel_test_")

import pdf_export  # noqa: E402
import server  # noqa: E402
from store import Store  # noqa: E402


def doc(no: str, body: str, kinda: str = "인정", title: str = "건축건설공사") -> dict[str, str]:
    """가짜 판정서 한 건."""
    return {"accnum": no, "kinda": kinda, "kindb": "건설관련 기능 종사자", "kindc": "근골격계질환(척추질환 제외)",
            "title": title, "noncontent": body}


DOCS = [
    doc("1001", "형틀목수로 근무하며 슬관절 통증. 쪼그려 앉기 반복."),
    doc("1002", "형틀목수로 근무하며 어깨 통증."),
    doc("1003", "조리사로 근무하며 슬관절 통증.", title="음식 및 숙박업"),
    doc("1004", "형틀목수이나 흡연력이 있고 슬관절 통증.", kinda="불인정"),
]


class FakeClient:
    """공단 결정서 API 흉내: cq(본문 한 낱말)·tq(제목)·kinda 조건으로 거른다."""

    def __init__(self, docs: list[dict[str, str]], inflate_total: int = 0) -> None:
        """inflate_total 을 주면 총건수를 부풀려 '일부만 훑음' 상황을 만든다."""
        self.docs, self.inflate_total, self.calls = docs, inflate_total, []

    def _filter(self, kinda: str = "", kindb: str = "", kindc: str = "", tq: str = "", cq: str = "") -> list[dict]:
        return [d for d in self.docs
                if (not cq or cq in d["noncontent"]) and (not tq or tq in d["title"]) and (not kinda or d["kinda"] == kinda)]

    def case_count(self, svc: str, **kw: str) -> int:
        """조건에 맞는 건수."""
        self.calls.append(("count", kw))
        return len(self._filter(**kw))

    def case_page(self, svc: str, page: int, size: int, **kw: str) -> tuple[int, list[dict]]:
        """한 쪽."""
        self.calls.append(("page", kw))
        rows = self._filter(**kw)
        return (self.inflate_total or len(rows)), rows[(page - 1) * size: page * size]


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeClient:
    """임시 보관본과 가짜 API를 서버에 끼운다."""
    client = FakeClient(DOCS)
    monkeypatch.setattr(server, "_store", Store(tmp_path / "t.sqlite"))
    monkeypatch.setattr(server, "_client", client)
    monkeypatch.setattr(server, "_scan_cache", type(server._scan_cache)())
    monkeypatch.setenv("COMWEL_UPDATE_CHECK", "0")
    return client


def test_tools_return_plain_text_and_have_hints() -> None:
    """도구 결과는 일반 글이고, 검색 도구는 읽기 전용·저장 도구는 쓰기로 표시된다."""
    import asyncio

    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    assert len(tools) == 12
    for name, tool in tools.items():
        assert tool.output_schema is None, name            # {"result": ...} 로 싸지 않음
        assert tool.annotations.read_only_hint is (name not in ("save_pdf", "update_precedents")), name
        assert tool.title


def test_single_keyword_goes_straight_to_server(env: FakeClient) -> None:
    """낱말 하나는 공단 서버 검색 한 번으로 끝낸다."""
    out = server.search_disease_rulings(keywords="어깨")
    assert "총 1건" in out and "판정위 사건번호 1002" in out
    assert [c[0] for c in env.calls] == ["page"]


def test_multi_keyword_scans_rarest_term_and_filters(env: FakeClient) -> None:
    """여러 낱말·제외어는 가장 드문 낱말로 받아 PC에서 거른다."""
    out = server.search_disease_rulings(keywords="형틀목수 슬관절 -흡연", result="")
    assert "총 1건" in out and "판정위 사건번호 1001" in out and "1004" not in out
    pages = [c[1] for c in env.calls if c[0] == "page"]
    assert pages and all(p.get("cq") in ("형틀목수", "슬관절") for p in pages)
    # 검색해 본 판정서는 보관되어 전문을 열 수 있다
    assert "쪼그려 앉기 반복" in server.get_disease_ruling("1001")


def test_title_filter_with_keyword(env: FakeClient) -> None:
    """업종(제목) 조건과 본문 낱말을 함께 쓴다."""
    out = server.search_disease_rulings(keywords="슬관절", industry="음식")
    assert "총 1건" in out and "1003" in out


def test_partial_scan_is_flagged(env: FakeClient) -> None:
    """후보가 너무 많아 다 훑지 못하면 그 사실을 알린다."""
    env.inflate_total = 99999
    out = server.search_disease_rulings(keywords="형틀목수 슬관절")
    assert "훑었습니다" in out


def test_get_uncached_ruling_guides_to_search(env: FakeClient) -> None:
    """검색해 본 적 없는 번호는 지어내지 않고 검색을 안내한다."""
    out = server.get_disease_ruling("9999")
    assert "보관본에 없습니다" in out and "search_disease_rulings" in out


def test_verify_quote_paths(env: FakeClient) -> None:
    """인용 대조: 일치·불일치·문장부호 모양만 다름·원문 없음."""
    server._store.save_cases("simsa", [{"accnum": "20170006202", "kinda": "취소", "kindb": "최초요양",
                                        "kindc": "근로자 여부", "title": "취소 청구",
                                        "noncontent": "원처분기관이 행한 ‘최초요양 불승인’ 처분을 취소한다."}])
    assert "[일치]" in server.verify_quote("심사결정서", "20170006202", "처분을 취소한다.")
    assert "[불일치]" in server.verify_quote("심사결정서", "20170006202", "처분을 기각한다.")
    near = server.verify_quote("심사결정서", "20170006202", "원처분기관이 행한 '최초요양 불승인' 처분")
    assert "문장부호 모양만 다름" in near and "‘최초요양 불승인’" in near
    assert "[확인 불가]" in server.verify_quote("심사결정서", "20179999999", "아무 문장이나 넣어 봄")


def test_precedent_tools_without_archive(env: FakeClient) -> None:
    """판례 보관본이 없으면 검색 결과를 지어내지 않고 상태를 알린다."""
    assert "보관본" in server.search_precedents(keywords="폐암")
    assert "보관본" in server.get_precedent("2014구합2765")


def test_save_pdf_limits_and_empty(env: FakeClient) -> None:
    """PDF 저장: 빈 목록·건수 초과는 저장하지 않는다."""
    assert "사건번호를 넣어" in server.save_pdf("판정서", ["  "])
    assert "최대 20건" in server.save_pdf("판정서", [str(i) for i in range(21)])


def test_save_pdf_site_down_is_not_reported_as_missing(env: FakeClient, tmp_path: Path,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """공단 사이트 접속 실패는 '없는 번호'가 아니라 접속 실패로 알리고, 원문 출력본으로 대신하지 않는다."""
    server.search_disease_rulings(keywords="어깨")     # 1002 보관

    def down(case_number: str) -> dict:
        raise pdf_export.SiteUnavailable("공단 사이트 접속 실패: 시간 초과")

    monkeypatch.setattr(pdf_export, "jil_meta", down)
    out = server.save_pdf("판정서", ["1002"], folder=str(tmp_path / "out"))
    assert "[실패]" in out and "접속 실패" in out and "저장 0건" in out
    assert not list((tmp_path / "out").glob("*.pdf"))


def test_save_pdf_stops_when_no_browser(env: FakeClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """브라우저가 없으면 첫 건에서 멈춘다(나머지도 같은 이유로 실패하므로)."""
    server._store.save_cases("simsa", [dict(doc("20170000001", "본문"), kinda="기각"),
                                       dict(doc("20170000002", "본문"), kinda="기각")])
    monkeypatch.setattr(pdf_export, "find_browser", lambda: None)
    monkeypatch.setattr(pdf_export, "pause", lambda: None)
    out = server.save_pdf("심사결정서", ["20170000001", "20170000002"], folder=str(tmp_path / "out"))
    assert out.count("[실패]") == 1 and "Edge 또는 Chrome" in out


# ── PC 보관본 검색(질병판정서·심사결정서를 다 받은 뒤) ──────────────
def ruling(no: str, order: str, body: str, kinda: str = "인정", title: str = "건축건설공사") -> dict[str, str]:
    """주문·신청내용을 갖춘 가짜 판정서."""
    return {"accnum": no, "kinda": kinda, "kindb": "", "kindc": "근골격계질환(척추질환 제외)", "title": title,
            "noncontent": f"주문\n\t{order}\n\t청구취지\n\t…\n\t신청내용\n\t{body}\n\t신청인주장\n\t…"}


ARCHIVE = [
    ruling("540020210000001", "신청 상병 ‘우측 슬관절 반월상 연골 파열’은 업무상 질병으로 인정한다.", "형틀 목공으로 20년. 쪼그려 앉는 작업."),
    ruling("540020200000002", "신청 상병 ‘요추 추간판 탈출증’은 인정하지 않는다.", "형틀목수. 과거 슬관절 치료력.", kinda="불인정"),
    ruling("540020190000003", "신청 상병 “양측 무릎 관절증”은 인정한다.", "조리원으로 근무.", title="음식 및 숙박업"),
    ruling("540020210000004", "신청 상병 ‘좌측 무릎 관절증’은 인정하지 않는다.", "거푸집 해체공.", kinda="불인정"),
]


@pytest.fixture()
def archived(env: FakeClient) -> FakeClient:
    """질병판정서 보관본을 다 받은 상태."""
    server._store.save_cases("jilbyeong", ARCHIVE, sync_id="s1")
    server._store.set_meta("jilbyeong_sync", {"at": "2026. 12. 8. 10:00", "ts": "2026-12-08T10:00:00",
                                              "count": len(ARCHIVE), "api_total": len(ARCHIVE)})
    return env


def test_archive_search_uses_no_api_and_ignores_spacing(archived: FakeClient) -> None:
    """보관본이 있으면 공단 서버를 부르지 않고, 띄어쓰기·같은 뜻 말을 넘어 찾는다."""
    out = server.search_disease_rulings(keywords="형틀목수|형틀목공|거푸집")
    assert "총 3건" in out and archived.calls == []
    assert "심의결과별 건수(같은 조건 전체): 불인정 2 · 인정 1" in out
    assert out.index("540020210000004") < out.index("540020210000001") < out.index("540020200000002")   # 최신순
    assert "주문: 신청 상병 ‘우측 슬관절 반월상 연골 파열’은" in out and "PC 보관본" in out
    assert "공단 서버 검색으로 대신" not in out


def test_archive_search_diagnosis_limits_to_claimed_disease(archived: FakeClient) -> None:
    """상병 한정: 본문에 '슬관절'이 스쳤을 뿐인 허리 사건은 나오지 않는다."""
    body = server.search_disease_rulings(keywords="형틀목수|형틀목공|거푸집 무릎|슬관절")
    assert "총 3건" in body and "540020200000002" in body
    out = server.search_disease_rulings(keywords="형틀목수|형틀목공|거푸집", diagnosis="무릎|슬관절|반월상")
    assert "총 2건" in out and "540020200000002" not in out and "신청 상병 무릎|슬관절|반월상" in out


def test_archive_search_result_filter_keeps_distribution(archived: FakeClient) -> None:
    """심의결과로 골라도, 같은 조건의 인정·불인정 건수는 함께 보여 준다."""
    out = server.search_disease_rulings(diagnosis="무릎|슬관절", result="인정")
    assert "총 2건" in out and "540020210000004" not in out
    assert "심의결과 조건을 뺀 전체 3건): 인정 2 · 불인정 1" in out
    none = server.search_disease_rulings(diagnosis="추간판", result="인정")
    assert "총 0건" in none and "심의결과 조건을 빼면 1건이 있습니다" in none


def test_archive_search_paging_year_and_empty_hint(archived: FakeClient) -> None:
    """쪽 넘김·연도 조건·결과 없을 때 안내."""
    p1 = server.search_disease_rulings(size=3)
    p2 = server.search_disease_rulings(size=3, page=2)
    assert "총 4건" in p1 and "전체 2쪽" in p1 and "### 4. 판정위 사건번호 540020190000003 (2019년 판정번호)" in p2
    assert "총 1건" in server.search_disease_rulings(year_from=2020, year_to=2020)
    assert "총 1건" in server.search_disease_rulings(industry="음식")
    empty = server.search_disease_rulings(diagnosis="손목")
    assert "총 0건" in empty and "| 로 묶어 넓혀" in empty and "keywords 로 옮기면" in empty


def test_archive_get_any_ruling_and_codes(archived: FakeClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """검색해 본 적 없는 번호도 열 수 있고, 분류 값은 보관본에서 센다."""
    monkeypatch.setattr(pdf_export, "jil_meta", lambda no: None)
    out = server.get_disease_ruling("540020190000003")
    assert "조리원으로 근무" in out
    missing = server.get_disease_ruling("540020199999999")
    assert "보관본에 없습니다" in missing and "짐작" in missing
    assert "[일치]" in server.verify_quote("판정서", "540020200000002", "과거 슬관절 치료력")
    codes = server.list_codes("판정서")
    assert "불인정 2" in codes and "2021 2" in codes and archived.calls == []


def test_update_precedents_source_builds_archive(env: FakeClient) -> None:
    """심사결정서 보관본을 지금 받으면, 그 뒤 검색은 보관본에서 한다."""
    env.docs = [dict(doc(f"2017000{i:04d}", f"주문\n청구인의 심사청구를 기각한다.\n청구취지\n출퇴근 중 사고 {i}"), kinda="기각")
                for i in range(6001, 6004)]
    out = server.update_precedents(source="심사결정서")
    assert "심사결정서 보관본 갱신 완료: 3건" in out
    env.calls.clear()
    found = server.search_review_decisions(keywords="출 퇴근|통근")
    assert "총 3건" in found and env.calls == [] and "심사결과별 건수(같은 조건 전체): 기각 3" in found
    log = server.precedent_update_log()
    assert "심사결정서 보관본 기준" in log and "질병판정서 보관본이 아직 없습니다" in log and "[심사결정서] 수동 갱신" in log


def test_fallback_says_so_and_supports_or_and_diagnosis(env: FakeClient) -> None:
    """보관본이 없을 때: 공단 서버 검색으로 대신했다고 알리고, 묶음·상병 한정은 PC에서 걸러 준다."""
    env.docs = ARCHIVE
    out = server.search_disease_rulings(keywords="형틀목수|거푸집", diagnosis="무릎")
    assert "총 1건" in out and "540020210000004" in out and "공단 서버 검색으로 대신" in out
    cqs = {c[1].get("cq") for c in env.calls if c[0] == "page"}
    assert cqs <= {"형틀목수", "거푸집", "무릎"} and cqs
