# -*- coding: utf-8 -*-
"""보관본(판례·심사결정서·질병판정서) 자동 갱신 테스트(가짜 공단 서버, 임시 DB, 인터넷 불필요)."""
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import auto_update  # noqa: E402
from api_client import ComwelApiError  # noqa: E402
from store import Store  # noqa: E402

NOW = datetime(2026, 11, 20, 9, 0)
CASE_KINDS = ("simsa", "jilbyeong")


class FakeClient:
    """공단 API 흉내. total=판례 총건수, cases=결정서 종류별 총건수, fail=오류를 낼 종류."""

    def __init__(self, total: int, fail: bool | set[str] = False, cases: dict[str, int] | None = None) -> None:
        """호출 횟수를 종류별로 센다."""
        self.total = total
        self.cases = {"simsa": 2, "jilbyeong": 2, **(cases or {})}
        self.fail = {"precedent", *CASE_KINDS} if fail is True else set(fail or ())
        self.count = {"precedent": 0, "simsa": 0, "jilbyeong": 0}

    @property
    def calls(self) -> int:
        """전체 호출 횟수."""
        return sum(self.count.values())

    def _page(self, name: str, total: int, page: int, size: int, body: str) -> tuple[int, list[dict[str, str]]]:
        self.count[name] += 1
        if name in self.fail:
            raise ComwelApiError("공단 서버 점검 중")
        start = (page - 1) * size
        n = max(0, min(size, total - start))
        return total, [{"accnum": f"{start + i}", "noncontent": body} for i in range(n)]

    def precedent_page(self, page: int, size: int) -> tuple[int, list[dict[str, str]]]:
        """판례 한 쪽 분량."""
        return self._page("precedent", self.total, page, size, "본문")

    def case_page(self, svc: str, page: int, size: int, **kw: str) -> tuple[int, list[dict[str, str]]]:
        """결정서 한 쪽 분량."""
        return self._page(svc, self.cases[svc], page, size, "주문\n새 본문\n청구취지")


def make_store(tmp_path: Path, count: int, synced: datetime | None, checked: datetime | None = None,
               cases: bool = True) -> Store:
    """판례 count건이 synced 시각에 받아진 보관본. cases=True면 결정서 보관본(각 2건)도 같은 때 받은 것으로 한다."""
    s = Store(tmp_path / "comwel.sqlite")
    if count:
        s.replace_precedents([{"accnum": str(i), "noncontent": "옛 본문"} for i in range(count)])
    if synced:
        s.set_meta("precedent_sync", {"at": "x", "ts": synced.isoformat(), "count": count, "api_total": count})
    if cases and synced:
        for svc in CASE_KINDS:
            s.save_cases(svc, [{"accnum": str(i), "noncontent": "주문\n옛 본문\n청구취지"} for i in range(2)], sync_id="old")
            s.set_meta(f"{svc}_sync", {"at": "x", "ts": synced.isoformat(), "count": 2, "api_total": 2})
    if checked:
        s.set_meta("precedent_check", {"ts": checked.isoformat(), "action": "none", "reason": ""})
    return s


def test_within_7_days_makes_no_api_call(tmp_path: Path) -> None:
    """마지막 확인 후 7일 이내면 공단 서버를 부르지 않는다."""
    s = make_store(tmp_path, 3, synced=NOW - timedelta(days=6))
    c = FakeClient(3)
    assert auto_update.run_auto_update(c, s, NOW)[0] == "skip"
    assert c.calls == 0


def test_after_7_days_same_count_only_checks(tmp_path: Path) -> None:
    """7일이 지났고 건수가 같으면 건수만 확인(보관본마다 호출 1번)하고 다시 받지 않는다."""
    s = make_store(tmp_path, 3, synced=NOW - timedelta(days=8))
    c = FakeClient(3)
    action, reason = auto_update.run_auto_update(c, s, NOW)
    assert action == "none" and "변경 없음" in reason
    assert c.count == {"precedent": 1, "simsa": 1, "jilbyeong": 1}
    assert s.db.execute("SELECT content FROM precedent LIMIT 1").fetchone()[0] == "옛 본문"
    assert "옛 본문" in s.get_case("jilbyeong", "0")["content"]
    # 확인 기록이 남아 다음 7일은 다시 부르지 않음
    assert auto_update.run_auto_update(c, s, NOW + timedelta(days=3))[0] == "skip"
    assert c.calls == 3


def test_count_changed_triggers_full_sync(tmp_path: Path) -> None:
    """건수가 바뀐 보관본만 전체를 다시 받는다."""
    s = make_store(tmp_path, 3, synced=NOW - timedelta(days=8))
    c = FakeClient(5)
    action, reason = auto_update.run_auto_update(c, s, NOW)
    assert action == "sync" and "3 → 5" in reason and "[판례]" in reason
    assert s.precedent_count() == 5
    assert "옛 본문" in s.get_case("jilbyeong", "0")["content"]        # 건수가 같은 판정서는 그대로


def test_case_count_changed_triggers_case_sync(tmp_path: Path) -> None:
    """판정서 건수가 바뀌면 판정서만 다시 받는다."""
    s = make_store(tmp_path, 3, synced=NOW - timedelta(days=8))
    c = FakeClient(3, cases={"jilbyeong": 4})
    action, reason = auto_update.run_auto_update(c, s, NOW)
    assert action == "sync" and "공단 질병판정서 건수 변경(2 → 4)" in reason
    assert s.case_count("jilbyeong") == 4 and "새 본문" in s.get_case("jilbyeong", "0")["content"]
    assert s.archive_info("jilbyeong")["api_total"] == 4
    assert "옛 본문" in s.get_case("simsa", "0")["content"]
    assert s.db.execute("SELECT content FROM precedent LIMIT 1").fetchone()[0] == "옛 본문"


def test_30_days_forces_sync_even_if_same_count(tmp_path: Path) -> None:
    """30일이 지나면 건수가 같아도 다시 받는다(내용 정정 대비)."""
    s = make_store(tmp_path, 3, synced=NOW - timedelta(days=31), checked=NOW - timedelta(days=8))
    c = FakeClient(3)
    action, reason = auto_update.run_auto_update(c, s, NOW)
    assert action == "sync" and "30일" in reason
    assert s.db.execute("SELECT content FROM precedent LIMIT 1").fetchone()[0] == "본문"
    assert "새 본문" in s.get_case("simsa", "1")["content"]


def test_empty_store_syncs_immediately(tmp_path: Path) -> None:
    """보관본이 비어 있으면 바로 받는다(설치 때 건너뛴 경우). 세 가지를 모두 받는다."""
    s = make_store(tmp_path, 0, synced=None)
    assert auto_update.run_auto_update(FakeClient(4), s, NOW)[0] == "sync"
    assert s.precedent_count() == 4 and s.case_count("jilbyeong") == 2 and s.case_count("simsa") == 2
    assert s.archive_info("jilbyeong") and s.archive_info("simsa")


def test_new_archives_are_fetched_right_after_upgrade(tmp_path: Path) -> None:
    """업데이트 직후: 판례는 어제 확인했어도(7일 이내), 아직 없는 판정서·심사결정서는 바로 받는다."""
    s = make_store(tmp_path, 3, synced=NOW - timedelta(days=20), checked=NOW - timedelta(days=1), cases=False)
    s.save_cases("jilbyeong", [{"accnum": "999", "noncontent": "예전에 검색하다 받아 둔 것"}])   # 전체 보관본은 아님
    c = FakeClient(3)
    action, reason = auto_update.run_auto_update(c, s, NOW)
    assert action == "sync" and "[질병판정서]" in reason and "[심사결정서]" in reason and "[판례]" not in reason
    assert c.count["precedent"] == 0
    assert s.case_count("jilbyeong") == 2 and s.get_case("jilbyeong", "999") is None
    assert auto_update.run_auto_update(c, s, NOW + timedelta(hours=1))[0] == "skip"


def test_failure_keeps_data_and_retries_next_day(tmp_path: Path) -> None:
    """공단 서버 오류면 기존 보관본을 지키고, 하루 뒤 다시 시도한다."""
    s = make_store(tmp_path, 3, synced=NOW - timedelta(days=8))
    action, _ = auto_update.run_auto_update(FakeClient(9, fail=True), s, NOW)
    assert action == "error" and s.precedent_count() == 3 and s.case_count("jilbyeong") == 2
    c = FakeClient(3)
    assert auto_update.run_auto_update(c, s, NOW + timedelta(hours=12))[0] == "skip"
    assert auto_update.run_auto_update(c, s, NOW + timedelta(days=1, minutes=1))[0] == "none"
    log = s.get_meta("precedent_check_log")
    assert [h["action"] for h in log] == ["error"] * 3 + ["none"] * 3


def test_one_archive_failure_does_not_block_others(tmp_path: Path) -> None:
    """판정서 API만 실패해도(예: 활용신청 안 함) 판례·심사결정서는 갱신하고, 판정서는 하루 뒤 다시 시도한다."""
    s = make_store(tmp_path, 3, synced=NOW - timedelta(days=8))
    c = FakeClient(5, fail={"jilbyeong"})
    action, reason = auto_update.run_auto_update(c, s, NOW)
    assert action == "error" and "[질병판정서] 실패" in reason and "3 → 5" in reason
    assert s.precedent_count() == 5 and s.case_count("jilbyeong") == 2
    assert auto_update.run_auto_update(FakeClient(5), s, NOW + timedelta(days=1, minutes=1))[0] == "none"


def test_lock_prevents_parallel_sync_and_stale_lock_is_cleared(tmp_path: Path) -> None:
    """다른 창이 받는 중이면 건너뛰고, 10분 넘게 소식이 없는 잠금은 비정상 종료로 보고 지운다."""
    s = make_store(tmp_path, 3, synced=NOW - timedelta(days=8))
    lock = auto_update.lock_for(s)
    assert lock.acquire()
    c = FakeClient(5)
    assert auto_update.run_auto_update(c, s, NOW)[0] == "busy" and c.calls == 0
    old = time.time() - 11 * 60
    os.utime(lock.path, (old, old))
    lock.touch(3, 62)                                   # 받는 쪽이 쪽마다 소식을 알리면 잠금이 유지된다
    assert auto_update.run_auto_update(c, s, NOW)[0] == "busy" and c.calls == 0
    os.utime(lock.path, (old, old))
    assert auto_update.run_auto_update(c, s, NOW)[0] == "sync"
    assert not lock.path.exists()


def test_disable_with_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """COMWEL_AUTO_UPDATE=0 이면 아무것도 하지 않는다."""
    monkeypatch.setenv("COMWEL_AUTO_UPDATE", "0")
    s = make_store(tmp_path, 0, synced=None)
    c = FakeClient(4)
    assert auto_update.run_auto_update(c, s, NOW)[0] == "off" and c.calls == 0


def test_old_meta_without_ts_is_understood() -> None:
    """예전 형식(at만 있는 기록)도 시각으로 읽는다."""
    assert auto_update.parse_time({"at": "2026. 10. 30. 21:23"}) == datetime(2026, 10, 30, 21, 23)
    assert auto_update.parse_time(None) is None


def test_status_text(tmp_path: Path) -> None:
    """상태 문구: 다음 확인 날짜, 아직 받지 않은 자료, 받는 중 표시."""
    s = make_store(tmp_path, 3, synced=NOW - timedelta(days=2))
    assert "2026. 11. 25. 이후" in auto_update.status_text(s, NOW)
    lock = auto_update.lock_for(s)
    lock.acquire()
    assert "받는 중" in auto_update.status_text(s, NOW)
    lock.release()
    s.db.execute("DELETE FROM meta WHERE key = 'jilbyeong_sync'")
    s.db.commit()
    assert "아직 받지 않은 자료" in auto_update.status_text(s, NOW)


def test_background_retries_while_locked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """잠겨 있으면(끊긴 내려받기의 잠금이 남은 경우 등) 포기하지 않고 기다렸다 다시 본다."""
    answers = iter([("busy", ""), ("busy", ""), ("sync", "받음"), ("none", "여기까지 오면 안 됨")])
    seen: list[str] = []

    def fake_run(client: object, store: Store) -> tuple[str, str]:
        seen.append(next(answers)[0])
        return seen[-1], ""

    monkeypatch.setattr(auto_update, "run_auto_update", fake_run)
    monkeypatch.setattr(auto_update, "BUSY_WAIT_SEC", 0)
    auto_update.start_background(str(tmp_path / "comwel.sqlite"), delay_sec=0).join(timeout=10)
    assert seen == ["busy", "busy", "sync"]
