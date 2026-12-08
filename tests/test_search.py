# -*- coding: utf-8 -*-
"""검색어 해석·발췌·인용 대조 단위 테스트(인터넷 불필요)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from search import compact, flat, fold, head_of, matches, order_text, parse_query, snippets, verify_quote  # noqa: E402

ORIGINAL = (
    "이 법원이 이 사건에 관하여 설시할 이유는 아래와 같이 추가하는 외에는 제1심판결의 이유 부분 기재와 같으므로, "
    "행정소송법 제8조 제2항, \n민사소송법 제420조 본문에\n의하여 이를 그대로 인용한다.\n"
    "그러나 제1심의 각 감정의가 “이 사건 상병은 업무로 인한 급성 스트레스로 인한 뇌출혈로 판단하기 어렵고”라고 감정하였다."
)


def test_parse_query_and_exclude_and_phrase() -> None:
    """AND·제외어·따옴표 구절을 나눈다(낱말 하나가 묶음 하나)."""
    inc, exc = parse_query('조리흄 폐암 -흡연 "업무상 재해"')
    assert inc == [["조리흄"], ["폐암"], ["업무상 재해"]]
    assert flat(inc) == ["조리흄", "폐암", "업무상 재해"]
    assert exc == ["흡연"]


def test_parse_query_or_groups() -> None:
    """낱말|낱말 은 한 묶음(또는). | 앞뒤를 띄어 써도, 구절을 섞어도, 전각 ｜ 를 써도 같다."""
    inc, exc = parse_query('형틀목수|"형틀 목공"|거푸집 무릎 | 슬관절 -흡연|음주')
    assert inc == [["형틀목수", "형틀 목공", "거푸집"], ["무릎", "슬관절"]]
    assert exc == ["흡연", "음주"]
    assert parse_query("무릎｜슬관절")[0] == [["무릎", "슬관절"]]
    # 빈 조각은 버린다
    assert parse_query("무릎||슬관절| |")[0] == [["무릎", "슬관절"]]
    assert parse_query("|") == ([], [])


def test_parse_query_smart_quotes_and_broken_quote() -> None:
    """둥근 따옴표와 짝 안 맞는 따옴표도 처리한다."""
    assert parse_query("“업무상 재해” 과로")[0] == [["업무상 재해"], ["과로"]]
    assert parse_query('"업무상 재해 과로')[0] == [["업무상"], ["재해"], ["과로"]]


def test_parse_query_empty() -> None:
    """빈 검색어."""
    assert parse_query("") == ([], [])
    assert parse_query("  -  ") == ([["-"]], [])


def test_matches_or_groups_and_case() -> None:
    """묶음마다 하나만 있으면 되고, 영문 대소문자는 가리지 않는다."""
    body = fold("형틀 목공으로 일하며 MRI 검사에서 반월상 연골 파열")
    assert matches(body, [["형틀목수", "형틀목공"], ["무릎", "반월상"]], [])
    assert not matches(body, [["형틀목수", "거푸집"], ["반월상"]], [])
    assert matches(body, [["mri"]], []) and matches(body, [["M R I"]], [])
    assert not matches(body, [["반월상"]], ["mri"])


def test_order_text_and_head_of() -> None:
    """주문 부분을 떼어 내고, 주문에 상병명이 없으면(유족 사건) 신청내용을 더한다."""
    ruling = ("주문\n\t신청인이 요양급여 신청한 상병 “우측 슬관절 내측 반월상 연골 파열”은 업무상 질병으로 인정한다.\n"
              "\t청구취지\n\t(2021.07.08.)\n\t신청내용\n\t과거 요추 추간판 탈출증으로 치료받은 적이 있다.\n\t신청인주장\n\t…")
    assert order_text(ruling).startswith("신청인이 요양급여 신청한 상병") and "청구취지" not in order_text(ruling)
    assert "슬관절내측반월상연골파열" in head_of(ruling)
    assert "추간판" not in head_of(ruling)            # 본문에만 스친 과거 병력은 상병으로 보지 않는다
    death = ("주문\n\t청구인이 유족급여 청구한 고인의 사망은 업무상 사망으로 불인정 한다.\n\t청구취지\n\t(2017.9.28.)\n"
             "\t신청내용\n\t고인은 ‘자발성 뇌교출혈’로 사망하였다.\n\t신청인주장\n\t장시간 근무로 과로하였다.")
    assert "자발성뇌교출혈" in head_of(death) and "장시간근무" not in head_of(death)
    # 심사결정서(맨 앞에 깨진 글자가 붙은 경우 포함)·형식이 다른 글
    assert order_text("？\n주문\n  청구인의 심사청구를 기각한다.\n\n청구취지\n  …") == "청구인의 심사청구를 기각한다."
    assert head_of("") == "" and order_text("형식이 다른 글") == "형식이 다른 글"


def test_matches_ignores_whitespace() -> None:
    """줄바꿈으로 끊긴 구절도 찾는다."""
    body = compact(ORIGINAL)
    assert matches(body, ["제2항, 민사소송법"], [])
    assert matches(body, ["뇌출혈", "감정의"], [])
    assert not matches(body, ["뇌출혈"], ["감정의"])
    assert not matches(body, ["폐암"], [])


def test_verify_quote_exact_match_with_whitespace_difference() -> None:
    """공백·줄바꿈만 다른 인용은 일치."""
    r = verify_quote(ORIGINAL, "행정소송법 제8조 제2항, 민사소송법 제420조 본문에 의하여")
    assert r["matched"] is True
    assert "행정소송법" in r["context"]


def test_verify_quote_detects_changed_word() -> None:
    """한 글자라도 바뀌면 불일치, 어긋난 위치를 알려 준다."""
    r = verify_quote(ORIGINAL, "행정소송법 제8조 제3항, 민사소송법")
    assert r["matched"] is False
    assert r["matched_prefix"] == len(compact("행정소송법 제8조 제"))
    assert r["mismatch_at"].startswith("3항")


def test_verify_quote_quote_marks_are_strict() -> None:
    """따옴표 모양도 원문 그대로여야 한다(곧은 따옴표로 바꾸면 불일치)."""
    assert verify_quote(ORIGINAL, "감정의가 “이 사건 상병은")["matched"] is True
    assert verify_quote(ORIGINAL, '감정의가 "이 사건 상병은')["matched"] is False


def test_verify_quote_empty() -> None:
    """빈 인용문은 불일치."""
    assert verify_quote(ORIGINAL, "   ")["matched"] is False


def test_snippets_around_term_across_linebreak() -> None:
    """줄바꿈을 사이에 둔 검색어 주변을 발췌한다."""
    out = snippets(ORIGINAL, ["본문에 의하여"], width=10)
    assert len(out) == 1
    assert "본문에 의하여" in out[0]
    assert out[0].startswith("…") and out[0].endswith("…")


def test_snippets_without_terms_returns_head() -> None:
    """검색어가 없으면 앞부분."""
    out = snippets("짧은 본문", [])
    assert out == ["짧은 본문"]


def test_verify_quote_near_match_returns_original_marks() -> None:
    """따옴표 모양만 다르면 '불일치'이되 원문 표기를 돌려준다."""
    r = verify_quote(ORIGINAL, '감정의가 "이 사건 상병은 업무로 인한')
    assert r["matched"] is False and r["near"] is True
    assert r["original"] == "감정의가 “이 사건 상병은 업무로 인한"


def test_verify_quote_near_match_dots_and_fullwidth() -> None:
    """가운뎃점(ㆍ/·)·전각 문자만 다른 경우도 원문 표기를 알려 준다."""
    original = "무릎꿇기ㆍ쪼그리기 자세（1－2시간）가 발생함"
    r = verify_quote(original, "무릎꿇기·쪼그리기 자세(1-2시간)가 발생함")
    assert r["matched"] is False and r["near"] is True
    assert r["original"] == original


def test_verify_quote_changed_word_is_not_near() -> None:
    """글자가 다르면 문장부호 차이로 취급하지 않는다."""
    r = verify_quote(ORIGINAL, '감정의가 "이 사건 질병은')
    assert r["matched"] is False and "near" not in r and "mismatch_at" in r
