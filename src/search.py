# -*- coding: utf-8 -*-
"""검색어 해석·발췌·인용 대조 도우미.

원문은 줄바꿈·띄어쓰기가 불규칙하므로(예: "제2항, \\n민사소송법"),
검색과 인용 대조는 모두 '공백을 뺀 글자열'끼리 비교한다. 그 밖의 글자(따옴표·괄호 등)는 그대로 비교한다.
"""
from __future__ import annotations

import re
import shlex
import unicodedata

WHITESPACE = re.compile(r"\s+")


def compact(text: str) -> str:
    """공백·줄바꿈을 모두 뺀 글자열."""
    return WHITESPACE.sub("", text or "")


def parse_query(query: str) -> tuple[list[list[str]], list[str]]:
    """검색어를 (포함 묶음 목록, 제외어 목록)으로 나눈다.

    - 띄어 쓴 낱말은 모두 들어 있어야 한다(AND). 각 낱말이 '묶음' 하나다.
    - 낱말|낱말 은 같은 묶음이다. 그 가운데 하나만 있으면 된다(같은 뜻 다른 말: 무릎|슬관절|반월상).
    - "따옴표로 묶은 구절"은 한 덩어리로 찾는다.
    - -낱말 은 그 낱말이 든 문서를 뺀다.
    """
    query = (query or "").replace("“", '"').replace("”", '"').replace("｜", "|")
    query = re.sub(r"\s*\|\s*", "|", query)   # '무릎 | 슬관절' 처럼 띄어 써도 한 묶음
    try:
        tokens = shlex.split(query, posix=True)
    except ValueError:  # 따옴표 짝이 안 맞으면 그냥 띄어쓰기로 나눔
        tokens = query.replace('"', " ").split()
    groups: list[list[str]] = []
    excludes: list[str] = []
    for tok in tokens:
        tok = tok.strip()
        negative = tok.startswith("-") and len(tok) > 1
        words = [w.strip() for w in (tok[1:] if negative else tok).split("|") if compact(w)]
        if not words:
            continue
        if negative:
            excludes.extend(words)
        else:
            groups.append(words)
    return groups, excludes


def as_groups(groups: list) -> list[list[str]]:
    """낱말 목록(["가", "나"])으로 받아도 묶음 목록([["가"], ["나"]])으로 맞춘다."""
    return [[g] if isinstance(g, str) else list(g) for g in groups]


def flat(groups: list) -> list[str]:
    """묶음 목록을 낱말 목록으로 편다(발췌 표시용)."""
    return [w for g in as_groups(groups) for w in g]


def fold(text: str) -> str:
    """검색 비교용 글자열: 공백을 빼고 영문(A~Z)은 소문자로(MRI = mri)."""
    return compact(text).encode("utf-8").lower().decode("utf-8")


def matches(text_folded: str, groups: list, excludes: list[str]) -> bool:
    """fold() 한 본문이 검색 조건을 만족하는지(묶음마다 하나 이상 포함, 제외어는 없음)."""
    return all(any(fold(t) in text_folded for t in g) for g in as_groups(groups)) and not any(
        fold(t) in text_folded for t in excludes
    )


_QUOTE_MARKS = re.compile(r"[‘’'“”\"「『]")
_ORDER_LIMIT = 1500   # 주문이 이보다 길면 형식이 다른 문서로 보고 앞부분만 쓴다
_CLAIM_LIMIT = 600


def order_text(content: str) -> str:
    """결정서 본문의 '주문' 부분 원문(맨 앞 ~ '청구취지' 앞). 형식이 다르면 앞 400자."""
    text = (content or "").lstrip("？? " + chr(9) + chr(13) + chr(10))
    i = text.find("청구취지")
    part = text[:i] if 0 < i <= _ORDER_LIMIT * 2 else text[:400]
    part = part.strip()
    return part[2:].strip() if part.startswith("주문") else part


def head_of(content: str) -> str:
    """상병 한정 검색에 쓰는 글(fold 한 것): 주문 + (주문에 상병명이 없으면) 신청내용.

    판정서 주문은 대개 신청 상병명을 따옴표로 묶어 적는다("신청 상병 ‘…’은 업무상 질병으로 인정한다").
    유족 사건처럼 주문에 상병명이 없는 경우("고인의 사망은 …")에는 상병명이 적힌 '신청내용' 부분을 더한다.
    """
    order = order_text(content)
    head = fold(order)[:_ORDER_LIMIT]
    if not _QUOTE_MARKS.search(order):
        body = fold(content)
        a = body.find("신청내용")
        if a >= 0:
            b = body.find("신청인주장", a)
            head += body[a + 4: b if 0 < b - a <= _CLAIM_LIMIT else a + _CLAIM_LIMIT]
    return head


def _loose_pattern(term: str) -> re.Pattern[str]:
    """글자 사이에 공백·줄바꿈이 끼어 있어도 찾는 정규식."""
    chars = [re.escape(c) for c in compact(term)]
    return re.compile(r"\s*".join(chars))


def snippets(text: str, terms: list[str], width: int = 120, limit: int = 2) -> list[str]:
    """검색어 주변 원문 발췌(최대 limit개). 검색어가 없으면 앞부분."""
    text = text or ""
    found: list[tuple[int, int]] = []
    for term in terms:
        if not compact(term):
            continue
        m = _loose_pattern(term).search(text)
        if m:
            found.append((m.start(), m.end()))
    if not found:
        head = WHITESPACE.sub(" ", text[: width * 2]).strip()
        return [head + ("…" if len(text) > width * 2 else "")]
    found.sort()
    out: list[str] = []
    last_end = -1
    for start, end in found:
        if start < last_end:  # 앞 발췌와 겹치면 건너뜀
            continue
        a, b = max(0, start - width), min(len(text), end + width)
        piece = WHITESPACE.sub(" ", text[a:b]).strip()
        out.append(("…" if a > 0 else "") + piece + ("…" if b < len(text) else ""))
        last_end = b
        if len(out) >= limit:
            break
    return out


# 모양만 다른 문장부호 묶음(대조는 엄격하게 하되, 이것만 다를 때는 원문 표기를 알려 주기 위한 표)
_PUNCT_MAP = str.maketrans({
    "‘": "'", "’": "'", "‚": "'", "′": "'", "`": "'", "´": "'",
    "“": '"', "”": '"', "„": '"', "″": '"',
    "ㆍ": "·", "‧": "·", "∙": "·", "•": "·", "・": "·", "⋅": "·",
    "–": "-", "—": "-", "―": "-", "−": "-", "‐": "-",
    "〜": "~", "∼": "~",
})


def _normalized(text: str) -> tuple[str, list[int]]:
    """공백을 빼고 문장부호 모양·전각/반각을 하나로 맞춘 글자열과, 각 글자의 원문 위치."""
    out: list[str] = []
    index: list[int] = []
    for i, ch in enumerate(text or ""):
        if ch.isspace():
            continue
        # 표를 먼저 적용한다(NFKC가 'ㆍ' 같은 글자를 다른 자모로 바꿔 버리기 전에), 전각→반각 뒤 한 번 더
        for c in unicodedata.normalize("NFKC", ch.translate(_PUNCT_MAP)).translate(_PUNCT_MAP):
            if not c.isspace():
                out.append(c)
                index.append(i)
    return "".join(out), index


def verify_quote(original: str, quote: str) -> dict[str, object]:
    """인용문이 원문에 글자 그대로 있는지 대조한다(공백 차이만 허용).

    돌려주는 값:
      matched: 일치 여부
      context: 일치하면 원문 해당 부분(앞뒤 조금 포함)
      near/original: 불일치이지만 문장부호 모양(따옴표·가운뎃점·줄표 등)만 다를 때, 원문 표기 그대로의 해당 부분
      matched_prefix: 불일치 시, 인용문 앞에서부터 원문과 맞는 글자 수
      mismatch_at: 불일치 시, 처음 어긋나는 인용문 부분
    """
    q = compact(quote)
    if not q:
        return {"matched": False, "reason": "인용문이 비어 있습니다."}
    body = compact(original)
    if q in body:
        m = _loose_pattern(quote).search(original)
        context = ""
        if m:
            a, b = max(0, m.start() - 60), min(len(original), m.end() + 60)
            context = WHITESPACE.sub(" ", original[a:b]).strip()
        return {"matched": True, "context": context}

    # 따옴표·가운뎃점 같은 문장부호의 '모양'만 다른 경우: 원문 표기를 그대로 돌려줘서 고쳐 인용할 수 있게 한다
    norm_quote, _ = _normalized(quote)
    norm_body, index = _normalized(original)
    pos = norm_body.find(norm_quote) if norm_quote else -1
    if pos >= 0:
        span = original[index[pos]: index[pos + len(norm_quote) - 1] + 1]
        return {"matched": False, "near": True, "original": WHITESPACE.sub(" ", span).strip()}

    # 앞에서부터 어디까지 맞는지 이분 탐색
    lo, hi = 0, len(q)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if q[:mid] in body:
            lo = mid
        else:
            hi = mid - 1
    return {
        "matched": False,
        "matched_prefix": lo,
        "quote_length": len(q),
        "mismatch_at": q[lo: lo + 30],
    }
