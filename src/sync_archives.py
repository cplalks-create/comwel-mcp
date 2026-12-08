# -*- coding: utf-8 -*-
"""질병판정서·심사결정서 전체 내려받기(PC 보관본) + 보관본 3종을 한 번에 받는 명령.

공단 서버의 검색은 띄어쓰기를 구분하고('형틀목수' 439건 / '형틀 목수' 152건), '또는' 검색이나
상병(주문) 한정 검색이 안 된다. 그래서 판례처럼 전체를 받아 PC에서 검색한다.
  - 질병판정서 약 6만 건: 1,000건씩 약 62번 호출, 4분 안팎
  - 심사결정서 3,000건: 3번 호출
(하루 호출 한도는 API마다 10,000번이다.)

실행:
    py -X utf8 src/sync_archives.py              # 판례·심사결정서·질병판정서 모두
    py -X utf8 src/sync_archives.py jilbyeong    # 하나만(precedent | simsa | jilbyeong)
"""
from __future__ import annotations

import math
import os
import sys
from datetime import datetime
from typing import Callable

from api_client import ComwelApiError, ComwelClient, patiently
from store import Store, now_text
from sync_precedents import sync_precedents

PAGE_SIZE = 1000
ARCHIVES = ("precedent", "simsa", "jilbyeong")   # 받는 순서(작은 것부터)
LABELS = {"precedent": "판례", "simsa": "심사결정서", "jilbyeong": "질병판정서"}
Progress = Callable[[int, int], None]
Beat = Callable[[], object]


def sync_cases(client: ComwelClient, store: Store, svc: str, progress: Progress | None = None,
               heartbeat: Beat | None = None) -> dict[str, object]:
    """결정서(svc='jilbyeong'|'simsa') 전체를 받아 보관본에 넣는다.

    한 쪽(1,000건)씩 받아 바로 넣으므로 메모리를 적게 쓰고, 받는 동안에도 검색은 계속된다.
    한 쪽이 일시 오류(HTTP 500 등)로 실패하면 기다렸다 그 쪽부터 다시 받는다(patiently).
    끝까지 다 받았을 때만 '이번에 보이지 않은 건'을 지우고 완료로 적는다. 덜 받았으면 기존 자료를 그대로 둔다.
    progress(받은 쪽, 전체 쪽)는 진행 표시, heartbeat()는 '아직 받는 중' 신호(잠금 파일 갱신)다.
    """
    sync_id = f"{datetime.now().isoformat(timespec='seconds')}-{os.getpid()}"
    total, items = patiently(lambda: client.case_page(svc, 1, PAGE_SIZE), heartbeat)
    if total <= 0:
        raise ComwelApiError(f"{LABELS[svc]} 총건수가 0으로 왔습니다. 잠시 뒤 다시 시도해 주세요.")
    pages = math.ceil(total / PAGE_SIZE)
    seen: set[str] = set()
    page = 1
    while True:
        seen.update(str(item.get("accnum") or "") for item in items)
        store.save_cases(svc, items, sync_id=sync_id)
        if heartbeat:
            heartbeat()
        if progress:
            progress(page, pages)
        if page >= pages or not items:
            break
        page += 1
        _, items = patiently(lambda: client.case_page(svc, page, PAGE_SIZE), heartbeat)
    seen.discard("")
    if len(seen) < total:
        raise ComwelApiError(
            f"{LABELS[svc]}를 다 받지 못했습니다(받은 {len(seen):,}건 / 총 {total:,}건). 기존 보관본을 그대로 둡니다.")
    marked = store.case_count(svc, sync_id)
    if marked != len(seen):
        # 다른 창에서 같은 자료를 동시에 받으면 서로의 표시를 덮어쓴다. 이때 마무리(삭제)하면 멀쩡한 건이 지워진다.
        raise ComwelApiError(
            f"{LABELS[svc]}를 받는 동안 다른 내려받기와 겹쳤습니다(받은 {len(seen):,}건 중 {marked:,}건만 확인). "
            "받은 자료는 그대로 두고, 다음에 다시 받습니다.")
    count = store.finish_case_sync(svc, sync_id)
    info: dict[str, object] = {"at": now_text(), "ts": datetime.now().isoformat(timespec="seconds"),
                               "count": count, "api_total": total}
    store.set_meta(f"{svc}_sync", info)
    return info


def sync_one(client: ComwelClient, store: Store, name: str, progress: Progress | None = None,
             heartbeat: Beat | None = None) -> dict[str, object]:
    """보관본 하나(name='precedent'|'simsa'|'jilbyeong')를 새로 받는다."""
    if name == "precedent":
        return sync_precedents(client, store, progress=progress, heartbeat=heartbeat)
    return sync_cases(client, store, name, progress=progress, heartbeat=heartbeat)


def main(argv: list[str] | None = None) -> int:
    """명령줄 실행 진입점."""
    import auto_update   # 서로 불러 쓰므로 여기서 불러온다

    names = [a for a in (sys.argv[1:] if argv is None else argv) if a in ARCHIVES] or list(ARCHIVES)
    store = Store()
    lock = auto_update.lock_for(store)
    if not lock.acquire():
        print("다른 Claude 창에서 이미 받는 중입니다. 몇 분 뒤 다시 확인해 주세요.", file=sys.stderr)
        return 0
    failed = 0
    try:
        client = ComwelClient()
        for name in names:
            label = LABELS[name]

            def progress(p: int, n: int, label: str = label) -> None:
                """진행 표시. 화면(터미널)이면 한 줄을 덮어쓰고, 아니면(Claude가 실행) 10쪽마다 한 줄씩."""
                lock.touch()
                if sys.stderr.isatty():
                    print(f"\r{label} 내려받는 중 {p}/{n}쪽", end="", file=sys.stderr)
                elif p == 1 or p % 10 == 0 or p == n:
                    print(f"{label} 내려받는 중 {p}/{n}쪽", file=sys.stderr, flush=True)

            try:
                info = sync_one(client, store, name, progress=progress, heartbeat=lock.touch)
                auto_update.record(store, datetime.now(), "sync", f"[{label}] 직접 실행 → {info['count']:,}건")
                print(f"\n{label} 완료: {info['count']:,}건 보관 ({info['at']})", file=sys.stderr)
            except ComwelApiError as exc:
                failed += 1
                print(f"\n{label} 실패: {exc}", file=sys.stderr)
    finally:
        lock.release()
    if failed:
        print("받지 못한 자료는 Claude를 켤 때 자동으로 다시 받습니다.", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
