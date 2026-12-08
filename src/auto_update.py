# -*- coding: utf-8 -*-
"""보관본(판례·심사결정서·질병판정서) 자동 갱신 확인.

MCP 서버가 켜질 때(= Claude를 켤 때) 뒤에서 한 번 실행된다. 보관본마다 따로 판단한다.
- 아직 받은 적이 없는 보관본은 바로 받는다(설치 때 건너뛴 경우, 새 버전에서 보관본이 늘어난 경우).
- 마지막 확인 후 7일이 안 지났으면 아무것도 하지 않는다(공단 서버 호출 0번).
- 7일이 지났으면 공단 서버에 총건수만 묻는다(보관본마다 호출 1번).
  건수가 보관본과 다르면 전체를 다시 받는다(판례 약 35번·1~2분, 질병판정서 약 62번·4분 안팎, 심사결정서 3번).
- 마지막으로 전체를 받은 지 30일이 지났으면 건수와 상관없이 다시 받는다
  (API에 날짜 칸이 없어, 건수는 같고 내용만 고쳐진 경우를 알아낼 방법이 없기 때문).
- 받는 동안에도 검색은 기존 보관본으로 계속된다(WAL). 실패하면 기존 보관본을 그대로 두고 하루 뒤 다시 시도한다.
- Claude 창이 여러 개여도 잠금 파일로 한 곳에서만 받는다.
- 환경변수 COMWEL_AUTO_UPDATE=0 이면 끈다.
"""
from __future__ import annotations

import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from api_client import ComwelApiError, ComwelClient
from store import Store, now_text
from sync_archives import ARCHIVES, LABELS, sync_one

CHECK_INTERVAL = timedelta(days=7)    # 건수 확인 주기
FORCE_INTERVAL = timedelta(days=30)   # 건수와 상관없이 다시 받는 주기
RETRY_AFTER_ERROR = timedelta(days=1)
LOCK_STALE = timedelta(minutes=10)    # 이보다 오래 소식이 없는 잠금 파일은 비정상 종료로 보고 지움(받는 쪽은 쪽마다 touch)
LOG_LIMIT = 30
BUSY_WAIT_SEC = 60.0                  # 잠겨 있으면 이만큼 기다렸다 다시 본다
BUSY_RETRIES = 15                     # 최대 15번(끊긴 내려받기의 잠금은 10분 뒤 풀리므로 그 뒤에 이어받게 된다)
DISABLE_ENV = "COMWEL_AUTO_UPDATE"


def log(msg: str) -> None:
    """표준오류로 기록(MCP 통신은 표준출력을 쓰므로 섞으면 안 됨)."""
    print(f"[comwel 자동 갱신] {msg}", file=sys.stderr, flush=True)


def parse_time(info: object) -> datetime | None:
    """meta 값에서 시각을 읽는다('ts' ISO 형식, 없으면 'at' 표시 형식 "2026. 10. 30. 21:23")."""
    if not isinstance(info, dict):
        return None
    ts = info.get("ts")
    if ts:
        try:
            return datetime.fromisoformat(str(ts))
        except ValueError:
            pass
    m = re.match(r"(\d{4})\. (\d{1,2})\. (\d{1,2})\. (\d{1,2}):(\d{2})", str(info.get("at", "")))
    if m:
        return datetime(*map(int, m.groups()))
    return None


def decide(now: datetime, stored_count: int, last_sync: datetime | None, last_check: datetime | None,
           api_total: Callable[[], int], label: str = "판례") -> tuple[str, str]:
    """보관본 하나의 할 일을 정한다. ('sync'=다시 받기 | 'none'=확인만 함 | 'skip'=아직 확인할 때 아님, 사유)

    stored_count 는 지난번에 다 받았을 때의 건수(받은 적이 없으면 0). api_total 은 건수 확인이 필요할 때만 부른다.
    """
    if stored_count == 0:
        return "sync", "보관본이 비어 있음"
    if last_check and now - last_check < CHECK_INTERVAL:
        return "skip", "마지막 확인 후 7일이 지나지 않음"
    if last_sync is None or now - last_sync >= FORCE_INTERVAL:
        return "sync", "30일 정기 갱신"
    total = api_total()
    if total != stored_count:
        return "sync", f"공단 {label} 건수 변경({stored_count:,} → {total:,})"
    return "none", f"변경 없음({total:,}건)"


class FileLock:
    """여러 Claude 창(여러 MCP 프로세스)이 동시에 받지 않도록 하는 잠금 파일."""

    def __init__(self, path: Path) -> None:
        """잠금 파일 경로."""
        self.path = path
        self.held = False

    def is_locked(self) -> bool:
        """누군가 받는 중인지(오래된 잠금은 무시)."""
        try:
            age = time.time() - self.path.stat().st_mtime
        except FileNotFoundError:
            return False
        return age < LOCK_STALE.total_seconds()

    def acquire(self) -> bool:
        """잠금을 잡는다. 이미 다른 곳에서 잡고 있으면 False."""
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, f"{os.getpid()} {datetime.now().isoformat(timespec='seconds')}".encode())
                os.close(fd)
                self.held = True
                return True
            except FileExistsError:
                if self.is_locked():
                    return False
                try:  # 비정상 종료로 남은 잠금 → 지우고 한 번 더
                    self.path.unlink()
                except FileNotFoundError:
                    pass
        return False

    def touch(self, *_: object) -> None:
        """아직 받는 중임을 알린다(잠금 파일 시각 갱신). 내려받기가 한 쪽 끝날 때마다 부른다.

        내려받기가 도중에 강제로 끊기면 잠금 파일이 남는데, 소식이 10분 끊기면 다른 창이 그 잠금을 지우고 이어받는다.
        """
        if self.held:
            try:
                os.utime(self.path)
            except OSError:
                pass

    def release(self) -> None:
        """잠금을 푼다."""
        if self.held:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
            self.held = False


def lock_for(store: Store) -> FileLock:
    """보관본 옆의 잠금 파일."""
    return FileLock(Path(store.path).with_suffix(".lock"))


def record(store: Store, now: datetime, action: str, reason: str, next_ts: datetime | None = None) -> None:
    """확인 결과를 남긴다(다음 확인 시점 계산용 + 최근 기록 30건)."""
    store.set_meta("precedent_check", {
        "ts": (next_ts or now).isoformat(timespec="seconds"), "action": action, "reason": reason})
    history = store.get_meta("precedent_check_log", [])
    if not isinstance(history, list):
        history = []
    history.append({"at": now_text(), "action": action, "reason": reason})
    store.set_meta("precedent_check_log", history[-LOG_LIMIT:])


def archive_state(store: Store, name: str) -> tuple[int, object]:
    """보관본 하나의 (지난번에 다 받았을 때의 공단 건수, 내려받기 기록). 받은 적이 없으면 (0, None)."""
    if name == "precedent":
        return store.precedent_count(), store.get_meta("precedent_sync")
    info = store.archive_info(name)
    return (int(info.get("api_total") or info["count"]) if info else 0), info


def api_total(client: ComwelClient, name: str) -> int:
    """공단 서버의 현재 총건수(호출 1번)."""
    if name == "precedent":
        return client.precedent_page(1, 1)[0]
    return client.case_page(name, 1, 1)[0]


def run_auto_update(client: ComwelClient, store: Store, now: datetime | None = None) -> tuple[str, str]:
    """자동 갱신 확인을 한 번 실행한다(보관본 3종을 차례로). (할 일, 사유)를 돌려준다.

    할 일은 가장 무거운 것 하나로 요약한다: error > sync > none > skip.
    한 보관본이 실패해도 나머지는 계속 확인한다(예: 그 API만 활용신청을 하지 않은 경우).
    """
    if os.environ.get(DISABLE_ENV, "1").strip() == "0":
        return "off", f"{DISABLE_ENV}=0 으로 꺼져 있음"
    now = now or datetime.now()
    lock = lock_for(store)
    if not lock.acquire():
        return "busy", "다른 Claude 창에서 갱신 중"
    try:
        checked = parse_time(store.get_meta("precedent_check"))
        done: list[tuple[str, str]] = []
        for name in ARCHIVES:
            label = LABELS[name]
            try:
                stored, info = archive_state(store, name)
                last_sync = parse_time(info)
                last_check = max((t for t in (last_sync, checked) if t), default=None)
                action, reason = decide(now, stored, last_sync, last_check,
                                        lambda: api_total(client, name), label)
                if action == "skip":
                    continue
                if action == "sync":
                    log(f"{label} 보관본을 받습니다 — {reason}")
                    result = sync_one(client, store, name, heartbeat=lock.touch)
                    reason = f"{reason} → {result['count']:,}건으로 갱신"
            except ComwelApiError as exc:
                action, reason = "error", f"실패(기존 보관본 유지): {exc}"
            done.append((action, f"[{label}] {reason}"))
            log(done[-1][1])
        if not done:
            return "skip", "마지막 확인 후 7일이 지나지 않음"
        failed = any(a == "error" for a, _ in done)
        for i, (action, reason) in enumerate(done):
            # 실패가 있으면 하루 뒤 다시 시도하도록 확인 시각을 앞당겨 적는다
            retry = now - CHECK_INTERVAL + RETRY_AFTER_ERROR if failed and i == len(done) - 1 else None
            record(store, now, action, reason, next_ts=retry)
        overall = next(a for a in ("error", "sync", "none") if any(a == x for x, _ in done))
        return overall, " / ".join(r for _, r in done)
    finally:
        lock.release()


def start_background(store_path: str, delay_sec: float = 5.0) -> threading.Thread:
    """서버 시작을 늦추지 않도록 별도 스레드에서 자동 갱신 확인을 실행한다.

    잠겨 있으면(다른 창이 받는 중이거나, 설치 점검처럼 서버가 잠깐 떴다 꺼지면서 내려받기가 끊겨 잠금이 남은 경우)
    1분마다 다시 본다. 그러지 않으면 받지 못한 자료가 다음에 Claude를 켤 때까지 그대로 남는다.
    """
    def worker() -> None:
        """잠시 기다렸다 자동 갱신을 확인한다(잠겨 있으면 1분마다 다시)."""
        time.sleep(delay_sec)
        try:
            for _ in range(BUSY_RETRIES + 1):
                if run_auto_update(ComwelClient(), Store(store_path))[0] != "busy":
                    break
                time.sleep(BUSY_WAIT_SEC)
        except Exception as exc:  # 자동 갱신 문제로 서버가 죽으면 안 됨
            log(f"예상하지 못한 오류(무시하고 계속): {exc!r}")

    th = threading.Thread(target=worker, name="comwel-auto-update", daemon=True)
    th.start()
    return th


def status_text(store: Store, now: datetime | None = None) -> str:
    """자동 갱신 상태 한 줄."""
    if os.environ.get(DISABLE_ENV, "1").strip() == "0":
        return "자동 갱신: 꺼짐"
    if lock_for(store).is_locked():
        return "자동 갱신: 지금 최신 자료를 받는 중(몇 분 걸림, 검색은 계속됨)"
    now = now or datetime.now()
    chk = store.get_meta("precedent_check")
    checked = parse_time(chk)
    states = [archive_state(store, name) for name in ARCHIVES]
    if any(stored == 0 for stored, _ in states):
        return "자동 갱신: 아직 받지 않은 자료가 있어, 다음에 Claude를 켤 때 받음"
    # 보관본마다 '마지막 확인'은 (자기 내려받기 시각, 공통 확인 시각) 중 늦은 쪽이고, 그중 가장 이른 것이 다음 확인을 정한다
    checks = [max(times) for times in ([t for t in (parse_time(info), checked) if t] for _, info in states) if times]
    last_check = min(checks) if checks else None
    if not last_check:
        return "자동 갱신: 다음에 Claude를 켤 때 확인"
    nxt = last_check + CHECK_INTERVAL
    nxt_text = "다음에 Claude를 켤 때" if nxt <= now else f"{nxt.year}. {nxt.month}. {nxt.day}. 이후"
    last = f" (마지막 확인 결과: {chk.get('reason')})" if isinstance(chk, dict) and chk.get("reason") else ""
    return f"자동 갱신: 다음 확인 {nxt_text}{last}"
