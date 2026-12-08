# -*- coding: utf-8 -*-
"""저장소 단위 테스트(임시 DB, 인터넷 불필요)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from api_client import ComwelApiError  # noqa: E402
from store import Store  # noqa: E402
from sync_precedents import sync_precedents  # noqa: E402

ROWS = [
    {"accnum": "2021구합80100", "courtname": "서울행정법원", "title": "요양불승인처분취소",
     "kinda": "기각", "kindb": "요양", "kindc": "업무상질병", "noncontent": "급식실 조리\n흄에 노출되어 폐암이 발병"},
    {"accnum": "(창원)2018누10708", "courtname": "부산고등법원", "title": "요양불승인처분취소",
     "kinda": "기각", "kindb": "요양", "kindc": "업무상질병", "noncontent": "통행료 수납 업무, 뇌출혈"},
    {"accnum": "2019두1", "courtname": "대법원", "title": "유족급여부지급처분취소",
     "kinda": "파기환송", "kindb": "유족", "kindc": "업무상사고", "noncontent": "출장 중 교통사고"},
]


@pytest.fixture()
def store(tmp_path: Path) -> Store:
    """임시 DB에 표본 판례 3건."""
    s = Store(tmp_path / "t.sqlite")
    s.replace_precedents(ROWS)
    return s


def test_search_by_words_ignoring_linebreak(store: Store) -> None:
    """줄바꿈으로 끊긴 '조리흄'도 찾는다."""
    total, rows = store.search_precedents(["조리흄", "폐암"], [])
    assert total == 1 and rows[0]["accnum"] == "2021구합80100"


def test_search_filters_and_exclude(store: Store) -> None:
    """분류 조건·법원·제외어."""
    assert store.search_precedents([], [], kinda="기각")[0] == 2
    assert store.search_precedents([], [], court="대법원")[0] == 1
    assert store.search_precedents([], ["뇌출혈"], kindb="요양")[0] == 1
    assert store.search_precedents(["없는말"], [])[0] == 0


def test_paging(store: Store) -> None:
    """쪽 나누기."""
    total, rows = store.search_precedents([], [], offset=2, limit=2)
    assert total == 3 and len(rows) == 1


def test_get_precedent_with_branch_prefix(store: Store) -> None:
    """'(창원)' 없이 번호만 넣어도 찾는다."""
    assert store.get_precedents("(창원)2018누10708")[0]["courtname"] == "부산고등법원"
    assert store.get_precedents("2018누10708")[0]["courtname"] == "부산고등법원"
    assert store.get_precedents("2099누1") == []


def test_get_precedent_does_not_match_partial_number(store: Store) -> None:
    """번호의 일부만 넣으면 다른 사건이므로 찾아 주지 않는다(엉뚱한 판결에 인용 대조되는 것 방지)."""
    store.replace_precedents(ROWS + [
        {"accnum": "2014구단360", "courtname": "부산지방법원", "noncontent": "가"},
        {"accnum": "2014구단3603", "courtname": "서울행정법원", "noncontent": "나"},
        {"accnum": "사건2024구합55136", "courtname": "서울행정법원", "noncontent": "다"},
        {"accnum": "2014구단360", "courtname": "서울행정법원", "noncontent": "라"},
    ])
    assert store.get_precedents("2014구단36") == []
    assert store.get_precedents("2018누1070") == []
    assert store.get_precedents("14구단360") == []
    assert sorted(r["courtname"] for r in store.get_precedents("2014구단360")) == ["부산지방법원", "서울행정법원"]
    # 앞머리('사건', '(창원)')는 있든 없든 같은 사건
    assert store.get_precedents("2024구합55136")[0]["accnum"] == "사건2024구합55136"
    assert store.get_precedents("사건 2018누10708")[0]["accnum"] == "(창원)2018누10708"


def test_replace_is_isolated_from_shared_connection(store: Store) -> None:
    """판례를 바꾸는 도중에도 평소 연결의 검색은 기존 자료를 보고, 실패하면 기존 자료가 그대로 남는다."""
    seen: list[int] = []

    def rows():
        yield {"accnum": "새1", "noncontent": "새 본문"}
        seen.append(store.precedent_count())                    # 갱신 도중 다른 도구의 검색
        seen.append(store.search_precedents(["폐암"], [])[0])
        raise RuntimeError("내려받기 실패")

    with pytest.raises(RuntimeError):
        store.replace_precedents(rows())
    assert seen == [3, 1]
    assert store.precedent_count() == 3
    assert store.get_precedents("새1") == []


def test_replace_success_then_visible(store: Store) -> None:
    """성공하면 평소 연결에서 새 자료가 보인다."""
    assert store.replace_precedents([{"accnum": "2020두1", "noncontent": "새"}]) == 1
    assert store.precedent_count() == 1


def test_search_precedents_or_group(store: Store) -> None:
    """판례도 묶음(또는) 검색이 된다."""
    assert store.search_precedents([["폐암", "뇌출혈"]], [])[0] == 2
    assert store.search_precedents([["폐암", "뇌출혈"], ["통행료"]], [])[0] == 1


def test_jilbyeong_cache(store: Store) -> None:
    """받아 본 판정서 보관·조회(본문은 압축해 두고, 꺼낼 때 원문 그대로)."""
    body = "주문\n\t신청 상병 ‘뇌경색’은 인정한다.\n\t청구취지\n\t…　전각 공백 포함"
    store.save_cases("jilbyeong", [{"accnum": "240020210001542", "kinda": "인정", "kindb": "주방장 및 조리사",
                                    "kindc": "뇌혈관질환", "title": "중식요리점", "noncontent": body}])
    row = store.get_case("jilbyeong", " 240020210001542 ")
    assert row is not None and row["kinda"] == "인정" and row["content"] == body and row["year"] == 2021
    assert store.get_case("jilbyeong", "1") is None
    raw = store.db.execute("SELECT typeof(z), length(z) FROM jilbyeong").fetchone()
    assert raw[0] == "blob"


def case(no: str, body: str, kinda: str = "인정", title: str = "건축건설공사", kindc: str = "근골격계질환") -> dict[str, str]:
    """가짜 판정서 한 건."""
    return {"accnum": no, "kinda": kinda, "kindb": "", "kindc": kindc, "title": title, "noncontent": body}


CASES = [
    case("540020210000001", "주문\n신청 상병 ‘우측 슬관절 반월상 연골 파열’은 인정한다.\n청구취지\n…\n신청내용\n형틀 목공으로 20년 근무. MRI 확인."),
    case("540020200000002", "주문\n신청 상병 ‘요추 추간판 탈출증’은 인정하지 않는다.\n청구취지\n…\n신청내용\n형틀목수. 과거 슬관절 치료력 있음.", kinda="불인정"),
    case("540020190000003", "주문\n신청 상병 “양측 무릎 관절증”은 인정한다.\n청구취지\n…\n신청내용\n조리원으로 근무.", title="음식 및 숙박업"),
    case("540020210000004", "주문\n신청 상병 ‘좌측　무릎 관절증’은 인정하지 않는다.\n청구취지\n…\n신청내용\n거푸집 해체공. 흡연력.", kinda="불인정"),
]


@pytest.fixture()
def archive(tmp_path: Path) -> Store:
    """임시 DB에 판정서 4건."""
    s = Store(tmp_path / "a.sqlite")
    s.save_cases("jilbyeong", CASES, sync_id="t1")
    return s


def test_scan_ignores_spacing_and_supports_or(archive: Store) -> None:
    """띄어쓰기가 달라도('형틀 목공' = '형틀목공'), 같은 뜻 말을 묶어도 찾는다. 최신 연도부터."""
    job = [["형틀목수", "형틀목공", "거푸집"]]
    assert [a for a, _ in archive.scan_cases("jilbyeong", job)] == [
        "540020210000004", "540020210000001", "540020200000002"]
    assert archive.scan_cases("jilbyeong", [["형틀 목 공"]]) == [("540020210000001", "인정")]
    assert archive.scan_cases("jilbyeong", [["mri"]]) == [("540020210000001", "인정")]
    assert archive.scan_cases("jilbyeong", job, excludes=["흡연"])[0][0] == "540020210000001"
    assert len(archive.scan_cases("jilbyeong", job, excludes=["흡연"])) == 2
    assert archive.scan_cases("jilbyeong", [["없는말"]]) == []
    assert len(archive.scan_cases("jilbyeong")) == 4
    # 전각 공백이 낀 문서는 검색용 글을 따로 두어(zc) 똑같이 찾는다
    assert archive.scan_cases("jilbyeong", [["좌측 무릎관절증"]]) == [("540020210000004", "불인정")]
    assert archive.db.execute("SELECT COUNT(*) FROM jilbyeong WHERE zc IS NOT NULL").fetchone()[0] == 1


def test_scan_head_limits_to_claimed_disease(archive: Store) -> None:
    """상병 한정: 본문에 '슬관절'이 스친 허리 사건(…0002)은 빠지고, 전각 공백이 낀 주문도 찾는다."""
    knee = [["무릎", "슬관절", "반월상"]]
    job = [["형틀목수", "형틀목공", "거푸집"]]
    body_hits = {a for a, _ in archive.scan_cases("jilbyeong", job + knee)}
    head_hits = {a for a, _ in archive.scan_cases("jilbyeong", job, head=knee)}
    assert "540020200000002" in body_hits and "540020200000002" not in head_hits
    assert head_hits == {"540020210000001", "540020210000004"}
    assert archive.scan_cases("jilbyeong", head=[["좌측무릎"]]) == [("540020210000004", "불인정")]
    assert {a for a, _ in archive.scan_cases("jilbyeong", head=knee, head_excludes=["관절증"])} == {"540020210000001"}


def test_scan_filters(archive: Store) -> None:
    """업종 일부·분류·연도 조건. 결과 분류(심의결과)는 거르지 않고 함께 돌려준다."""
    assert [a for a, _ in archive.scan_cases("jilbyeong", title="음식")] == ["540020190000003"]
    assert len(archive.scan_cases("jilbyeong", kindc="근골격계질환")) == 4
    assert archive.scan_cases("jilbyeong", kindc="없는 분류") == []
    assert [a for a, _ in archive.scan_cases("jilbyeong", year_from=2020, year_to=2020)] == ["540020200000002"]
    assert len(archive.scan_cases("jilbyeong", year_from=2020)) == 3
    assert sorted(k for _, k in archive.scan_cases("jilbyeong")) == ["불인정", "불인정", "인정", "인정"]
    assert archive.code_counts("jilbyeong", "kinda") == [("불인정", 2), ("인정", 2)]
    assert archive.code_counts("jilbyeong", "year")[0] == (2021, 2)
    assert [c["accnum"] for c in archive.get_cases("jilbyeong", ["540020190000003", "없음", "540020210000001"])] == [
        "540020190000003", "540020210000001"]


def test_case_year() -> None:
    """사건번호에서 연도 읽기(모양이 다르면 None)."""
    from store import case_year

    assert case_year("jilbyeong", "540020190002667") == 2019
    assert case_year("simsa", "20170006029") == 2017
    assert case_year("jilbyeong", "1001") is None and case_year("jilbyeong", "5400999900026670") is None
    assert case_year("simsa", "99990006029") is None


def test_old_case_tables_are_migrated(tmp_path: Path) -> None:
    """2026.11 이전 형식(압축 안 한 본문)의 표는 새 형식으로 옮겨져, 받아 둔 판정서를 그대로 열 수 있다."""
    import sqlite3

    path = tmp_path / "old.sqlite"
    db = sqlite3.connect(path)
    for table in ("jilbyeong", "simsa"):
        db.execute(f"CREATE TABLE {table} (accnum TEXT PRIMARY KEY, kinda TEXT, kindb TEXT, kindc TEXT, title TEXT,"
                   " content TEXT, compact TEXT, fetched_at TEXT)")
    db.execute("INSERT INTO jilbyeong VALUES('540020190002667','인정','','근골격계질환','건설','주문\n‘슬관절’ 인정\n청구취지',"
               "'주문‘슬관절’인정청구취지','2026. 11. 1. 10:00')")
    db.commit()
    db.close()
    s = Store(path)
    row = s.get_case("jilbyeong", "540020190002667")
    assert row["content"] == "주문\n‘슬관절’ 인정\n청구취지" and row["year"] == 2019
    assert s.scan_cases("jilbyeong", head=[["슬관절"]]) == [("540020190002667", "인정")]
    cols = [r[1] for r in s.db.execute("PRAGMA table_info(jilbyeong)")]
    assert "compact" not in cols and cols[-2:] == ["zc", "z"]
    assert s.archive_info("jilbyeong") is None          # 받아 본 것 몇 건이 있을 뿐, 전체 보관본은 아니다
    Store(path)                                          # 다시 열어도 문제없다


def test_review_decision_cache_is_separate(store: Store) -> None:
    """심사결정서는 판정서와 따로 보관된다(같은 번호여도 섞이지 않음)."""
    store.save_cases("simsa", [{"accnum": "20170006029", "kinda": "기각", "kindb": "최초요양",
                                "kindc": "법리해석", "title": "진폐 요양급여 등 부지급 처분 취소 청구",
                                "noncontent": "청구인의 심사청구를 기각한다."}])
    assert store.get_case("simsa", "20170006029")["kindb"] == "최초요양"
    assert store.get_case("jilbyeong", "20170006029") is None
    with pytest.raises(ValueError):
        store.get_case("precedent; DROP TABLE meta", "1")


def test_forbidden_api_gives_clear_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """활용신청하지 않은 API(403)는 재시도 없이 '활용신청 확인' 안내를 낸다."""
    import urllib.error
    import urllib.request

    import api_client

    calls = []

    def fake_urlopen(url: str, timeout: int = 0) -> None:
        calls.append(url)
        raise urllib.error.HTTPError(url, 403, "Forbidden", None, None)  # type: ignore[arg-type]

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(ComwelApiError, match="활용신청"):
        api_client.ComwelClient("TESTKEY").case_codes("simsa", "kinda")
    assert len(calls) == 1


def test_key_status_never_prints_key(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """키 상태 확인은 길이만 출력하고, 키가 없으면 NONE·종료코드 2."""
    import check_key

    monkeypatch.setattr(check_key, "load_service_key", lambda: "ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    assert check_key.key_status() == 0
    out = capsys.readouterr().out
    assert out.strip() == "SET len=26" and "ABC" not in out

    def no_key() -> str:
        raise ComwelApiError("없음")

    monkeypatch.setattr(check_key, "load_service_key", no_key)
    assert check_key.key_status() == 2
    assert capsys.readouterr().out.strip() == "NONE"


class FakeClient:
    """판례 API 흉내(쪽마다 정해진 건수)."""

    def __init__(self, total: int, deliver: int) -> None:
        """total=API가 알려 주는 총건수, deliver=실제로 돌려줄 건수."""
        self.total, self.deliver = total, deliver

    def precedent_page(self, page: int, size: int) -> tuple[int, list[dict[str, str]]]:
        """한 쪽 분량."""
        start = (page - 1) * size
        n = max(0, min(size, self.deliver - start))
        return self.total, [{"accnum": f"{start + i}", "noncontent": "본문"} for i in range(n)]


def test_sync_replaces_all(store: Store) -> None:
    """전체 갱신: 2,500건 → 3쪽 받아 통째로 교체."""
    info = sync_precedents(FakeClient(2500, 2500), store)
    assert info["count"] == 2500 and store.precedent_count() == 2500
    assert store.get_meta("precedent_sync")["api_total"] == 2500


def test_sync_keeps_old_data_when_incomplete(store: Store) -> None:
    """덜 받으면 기존 보관본을 지키고 오류."""
    with pytest.raises(ComwelApiError):
        sync_precedents(FakeClient(2500, 2400), store)
    assert store.precedent_count() == 3


class FakeCaseClient:
    """결정서 API 흉내. docs=공단에 있는 문서, total=알려 주는 총건수(없으면 실제 건수)."""

    def __init__(self, docs: list[dict[str, str]], total: int | None = None) -> None:
        """호출한 쪽 번호를 적어 둔다."""
        self.docs, self.total, self.pages = docs, total, []

    def case_page(self, svc: str, page: int, size: int, **kw: str) -> tuple[int, list[dict[str, str]]]:
        """한 쪽 분량."""
        self.pages.append(page)
        return (self.total or len(self.docs)), self.docs[(page - 1) * size: page * size]


def test_sync_cases_downloads_all_and_drops_vanished(archive: Store) -> None:
    """전체 내려받기: 쪽마다 넣고, 끝나면 공단에서 사라진 건을 지우고 완료로 적는다."""
    from sync_archives import sync_cases

    assert archive.archive_info("jilbyeong") is None
    docs = [case(f"54002021{i:07d}", f"주문\n‘상병 {i}’\n청구취지") for i in range(1, 2301)]
    client = FakeCaseClient(docs)
    info = sync_cases(client, archive, "jilbyeong")
    assert client.pages == [1, 2, 3] and info["count"] == 2300 and info["api_total"] == 2300
    assert archive.case_count("jilbyeong") == 2300
    assert archive.get_case("jilbyeong", "540020200000002") is None      # 이번에 보이지 않은 건은 지워짐
    assert archive.archive_info("jilbyeong")["count"] == 2300


def test_sync_cases_keeps_old_data_when_incomplete(archive: Store) -> None:
    """덜 받으면 아무것도 지우지 않고, 완료로 적지 않는다(다음에 다시 받음)."""
    from sync_archives import sync_cases

    with pytest.raises(ComwelApiError, match="다 받지 못했습니다"):
        sync_cases(FakeCaseClient([case("540020210000009", "새 문서")], total=1500), archive, "jilbyeong")
    assert archive.get_case("jilbyeong", "540020200000002") is not None
    assert archive.archive_info("jilbyeong") is None
    with pytest.raises(ComwelApiError, match="0"):
        sync_cases(FakeCaseClient([]), archive, "simsa")


def test_search_result_survives_lookup_during_sync(archive: Store) -> None:
    """내려받는 도중 검색하다 받은 문서(save_cases, 표시 없음)가 같은 번호를 덮어써도 내려받기 표시는 남는다."""
    archive.save_cases("jilbyeong", [CASES[0]])                    # 공단 서버 검색 결과로 다시 저장된 경우
    assert archive.finish_case_sync("jilbyeong", "t1") == 4        # 't1' 표시가 지워졌다면 여기서 사라진다


def test_quota_error_has_korean_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    """하루 호출 한도 초과(코드 22) 같은 포털 오류에는 조치 안내를 붙인다."""
    import io
    import urllib.request

    import api_client

    body = ("<OpenAPI_ServiceResponse><cmmMsgHeader><errMsg>SERVICE ERROR</errMsg>"
            "<returnAuthMsg>LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR</returnAuthMsg>"
            "<returnReasonCode>22</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>").encode()

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout=0: Resp(body))
    with pytest.raises(ComwelApiError, match="한도"):
        api_client.ComwelClient("TESTKEY").case_count("jilbyeong", cq="폐암")
    assert api_client.error_hint("00") == "" and api_client.error_hint(None) == ""


class FlakyClient(FakeCaseClient):
    """정해진 쪽에서 몇 번 실패한 뒤 정상으로 돌아오는 공단 API 흉내."""

    def __init__(self, docs: list[dict[str, str]], fail_page: int, fail_times: int, transient: bool = True) -> None:
        """fail_page 쪽을 fail_times 번 실패시킨다. transient=False면 기다려도 풀리지 않는 오류로 낸다."""
        super().__init__(docs)
        self.fail_page, self.left, self.transient = fail_page, fail_times, transient

    def case_page(self, svc: str, page: int, size: int, **kw: str) -> tuple[int, list[dict[str, str]]]:
        """실패할 차례면 오류, 아니면 한 쪽 분량."""
        if page == self.fail_page and self.left > 0:
            self.left -= 1
            self.pages.append(page)
            error = ComwelApiError("API 통신 실패: HTTP Error 500: Internal Server Error")
            error.transient = self.transient
            raise error
        return super().case_page(svc, page, size)


@pytest.fixture()
def no_wait(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """재시도 대기를 실제로 기다리지 않고, 기다리려던 시간만 적어 둔다."""
    import api_client

    waited: list[float] = []
    monkeypatch.setattr(api_client.time, "sleep", waited.append)
    return waited


def test_sync_cases_waits_and_resumes_on_transient_error(archive: Store, no_wait: list[float]) -> None:
    """한 쪽이 일시 오류(HTTP 500)로 두 번 실패해도, 기다렸다 그 쪽부터 이어 받아 끝까지 받는다."""
    from sync_archives import sync_cases

    docs = [case(f"54002021{i:07d}", f"주문\n‘상병 {i}’\n청구취지") for i in range(1, 2301)]
    client = FlakyClient(docs, fail_page=2, fail_times=2)
    beats: list[int] = []
    info = sync_cases(client, archive, "jilbyeong", heartbeat=lambda: beats.append(1))
    assert info["count"] == 2300 and client.pages == [1, 2, 2, 2, 3]
    assert no_wait == [10.0, 30.0]                       # 10초, 30초를 기다렸다 다시 받음
    assert len(beats) == 5                               # 쪽마다 3번 + 기다리기 전 2번('아직 받는 중' 신호)
    assert archive.archive_info("jilbyeong")["count"] == 2300


def test_sync_cases_gives_up_after_waits_and_keeps_old_data(archive: Store, no_wait: list[float]) -> None:
    """세 번을 기다려도 안 되면 그만두되, 기존 자료는 지우지 않고 완료로도 적지 않는다."""
    from sync_archives import sync_cases

    docs = [case(f"54002021{i:07d}", "주문\n‘상병’\n청구취지") for i in range(1, 1501)]
    client = FlakyClient(docs, fail_page=2, fail_times=99)
    with pytest.raises(ComwelApiError, match="500"):
        sync_cases(client, archive, "jilbyeong")
    assert no_wait == [10.0, 30.0, 60.0] and client.pages == [1, 2, 2, 2, 2]
    assert archive.get_case("jilbyeong", "540020200000002") is not None
    assert archive.archive_info("jilbyeong") is None


def test_patiently_does_not_wait_for_permanent_error(no_wait: list[float]) -> None:
    """인증키·활용신청·한도처럼 기다려도 풀리지 않는 오류는 기다리지 않고 바로 낸다."""
    from api_client import patiently

    calls: list[int] = []

    def fetch() -> None:
        """늘 실패하는 호출."""
        calls.append(1)
        raise ComwelApiError("접근 거부(HTTP 403)")

    with pytest.raises(ComwelApiError, match="403"):
        patiently(fetch)
    assert len(calls) == 1 and no_wait == []


def test_request_marks_only_network_failures_as_transient(monkeypatch: pytest.MonkeyPatch, no_wait: list[float]) -> None:
    """서버 오류(500)는 '잠시 뒤 다시 하면 될 수 있는 실패'로, 접근 거부(403)는 그렇지 않은 실패로 표시한다."""
    import urllib.error
    import urllib.request

    import api_client

    def fail_with(code: int) -> None:
        """urlopen 이 늘 이 HTTP 오류를 내게 한다."""
        def fake_urlopen(url: str, timeout: int = 0) -> None:
            raise urllib.error.HTTPError(url, code, "오류", None, None)  # type: ignore[arg-type]
        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    client = api_client.ComwelClient("TESTKEY")
    fail_with(500)
    with pytest.raises(ComwelApiError, match="통신 실패") as server_error:
        client.case_page("jilbyeong", 1, 10)
    fail_with(403)
    with pytest.raises(ComwelApiError, match="활용신청") as forbidden:
        client.case_page("jilbyeong", 1, 10)
    assert server_error.value.transient is True and forbidden.value.transient is False


def test_sync_cases_refuses_to_finish_when_another_download_overlapped(archive: Store) -> None:
    """두 곳에서 같은 자료를 동시에 받아 표시가 섞이면, 마무리(삭제)하지 않고 다음으로 미룬다."""
    from sync_archives import sync_cases

    docs = [case(f"54002021{i:07d}", "주문\n‘상병’\n청구취지") for i in range(1, 1501)]

    class Overlapping(FakeCaseClient):
        """2쪽을 받을 때 다른 내려받기가 1쪽 분량을 자기 표시로 덮어쓴 상황."""

        def case_page(self, svc: str, page: int, size: int, **kw: str) -> tuple[int, list[dict[str, str]]]:
            """2쪽을 줄 때 앞서 받은 건의 표시를 남의 것으로 바꾼다."""
            if page == 2:
                archive.save_cases(svc, self.docs[:500], sync_id="다른 내려받기")
            return super().case_page(svc, page, size)

    with pytest.raises(ComwelApiError, match="겹쳤습니다"):
        sync_cases(Overlapping(docs), archive, "jilbyeong")
    assert archive.case_count("jilbyeong") == 1502        # 받은 1,500건 + 원래 있던 것 중 번호가 다른 2건(지우지 않음)
    assert archive.get_case("jilbyeong", "540020200000002") is not None
    assert archive.archive_info("jilbyeong") is None


def test_sync_precedents_waits_on_transient_error(store: Store, no_wait: list[float]) -> None:
    """판례 내려받기도 한 쪽의 일시 오류는 기다렸다 다시 받는다."""
    class Flaky(FakeClient):
        """2쪽이 한 번 실패한다."""

        failed = False

        def precedent_page(self, page: int, size: int) -> tuple[int, list[dict[str, str]]]:
            """2쪽 첫 호출만 일시 오류."""
            if page == 2 and not self.failed:
                self.failed = True
                error = ComwelApiError("API 통신 실패: timed out")
                error.transient = True
                raise error
            return super().precedent_page(page, size)

    beats: list[int] = []
    info = sync_precedents(Flaky(2500, 2500), store, heartbeat=lambda: beats.append(1))
    assert info["count"] == 2500 and no_wait == [10.0] and len(beats) == 4
