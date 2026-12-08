# -*- coding: utf-8 -*-
"""PC 보관용 SQLite 저장소.

- precedent: 산재 판례 판결문 전체(API에 검색어 기능이 없어 통째로 내려받아 검색)
- jilbyeong: 질병판정서 전체, simsa: 심사결정서 전체
             (공단 서버 검색은 띄어쓰기를 구분하고 '또는' 검색·상병 한정이 안 되어, 통째로 받아 PC에서 검색)
- meta:      내려받은 날짜·건수, 분류 코드 목록 등

판정서·결정서 본문은 압축해서 둔다(압축하지 않으면 판정서만 1GB를 넘는다).
  z  = 원문 압축본. 열람·인용 대조에 쓰고, 검색할 때도 이것을 풀어 공백을 빼고 낱말을 찾는다.
  zc = 검색용 글(공백을 빼고 영문을 소문자로 바꾼 것) 압축본. 원문에 전각 공백 같은 특수 공백이 있어
       빠른 방법(바이트 단위 공백 제거)으로는 검색용 글을 똑같이 만들 수 없는 문서(약 1%)에만 둔다.
       (두 벌을 모두 두면 검색은 1초쯤 빨라지지만 파일이 230MB쯤 커진다 — 2026. 12. 8. 실측)
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import zlib
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable

from search import as_groups, compact, fold, head_of

DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
ZLIB_LEVEL = 6   # 9와 크기 차이가 거의 없고 훨씬 빠르다(실측)
ASCII_SPACE = b" \t\n\r\x0b\x0c"

SCHEMA = """
CREATE TABLE IF NOT EXISTS precedent (
    id INTEGER PRIMARY KEY,
    accnum TEXT NOT NULL,
    courtname TEXT,
    title TEXT,
    kinda TEXT,
    kindb TEXT,
    kindc TEXT,
    content TEXT,
    compact TEXT
);
CREATE INDEX IF NOT EXISTS idx_precedent_accnum ON precedent(accnum);
CREATE TABLE IF NOT EXISTS site_meta (
    source TEXT,
    case_key TEXT,
    value TEXT,
    fetched_at TEXT,
    PRIMARY KEY (source, case_key)
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

# 큰 칸(zc, z)을 맨 뒤에 둔다 — 분류·연도·주문만 보는 검색이 본문 압축본을 읽지 않도록
CASE_SCHEMA = """
CREATE TABLE IF NOT EXISTS {table} (
    accnum TEXT PRIMARY KEY,
    kinda TEXT,
    kindb TEXT,
    kindc TEXT,
    title TEXT,
    year INTEGER,
    head TEXT,
    sync_id TEXT,
    fetched_at TEXT,
    zc BLOB,
    z BLOB
);
"""
CASE_TABLES = ("jilbyeong", "simsa")


def _case_table(svc: str) -> str:
    """결정서 종류 → 표 이름(정해진 값만 허용)."""
    if svc not in CASE_TABLES:
        raise ValueError(f"알 수 없는 결정서 종류: {svc}")
    return svc


def case_core(accnum: str) -> str:
    """사건번호에서 공백과 앞머리(숫자가 아닌 글자: '사건', '(창원)' 등)를 뗀 몸통. 예: '(창원)2018누10708' → '2018누10708'."""
    return re.sub(r"^[^0-9]+", "", compact(accnum))


def case_year(svc: str, accnum: str) -> int | None:
    """사건번호에 들어 있는 연도. 모양이 다르면 None.

    - 질병판정서: 판정위 사건번호 15자리의 5~8번째(판정번호 연도. 예: 540020190002667 → 2019 판정 제2667호).
      판정일의 연도와 다를 수 있다(전년도 번호로 이듬해 판정).
    - 심사결정서: 심사사건번호 11자리의 앞 4자리(접수 연도).
    """
    num = compact(accnum)
    if not num.isdigit():
        return None
    if svc == "jilbyeong" and len(num) == 15:
        year = int(num[4:8])
    elif svc == "simsa" and len(num) == 11:
        year = int(num[:4])
    else:
        return None
    return year if 1990 <= year <= 2100 else None


def now_text() -> str:
    """현재 시각(YYYY. M. D. HH:MM 형식)."""
    n = datetime.now()
    return f"{n.year}. {n.month}. {n.day}. {n:%H:%M}"


def pack(text: str) -> bytes:
    """글을 압축한다."""
    return zlib.compress((text or "").encode("utf-8"), ZLIB_LEVEL)


def unpack(blob: bytes | None) -> str:
    """압축본을 글로 푼다."""
    return zlib.decompress(blob).decode("utf-8") if blob else ""


def needle(term: str) -> bytes:
    """검색어를 검색용 글과 같은 모양의 바이트로 바꾼다. UTF-8은 바이트끼리 견줘도 글자 단위로 어긋나지 않는다."""
    return fold(term).encode("utf-8")


def quick_fold(raw: bytes) -> bytes:
    """원문 바이트에서 흔한 공백(띄어쓰기·탭·줄바꿈)을 빼고 영문을 소문자로 바꾼다(검색 때 쓰는 빠른 방법)."""
    return raw.translate(None, ASCII_SPACE).lower()


class Store:
    """SQLite 저장소."""

    def __init__(self, path: str | Path | None = None) -> None:
        """DB 파일을 열고 표를 만든다(옛 형식 표가 있으면 새 형식으로 옮긴다)."""
        if path is None:
            data_dir = Path(os.environ.get("COMWEL_MCP_DATA", DEFAULT_DATA_DIR))
            data_dir.mkdir(parents=True, exist_ok=True)
            path = data_dir / "comwel.sqlite"
        self.path = str(path)
        self.db = sqlite3.connect(self.path, check_same_thread=False, timeout=60)
        self.db.row_factory = sqlite3.Row
        # WAL: 자료를 다시 받는 동안에도 다른 연결(검색)은 기존 자료를 계속 읽을 수 있다
        self.db.execute("PRAGMA journal_mode=WAL")
        self._migrate_case_tables()
        self.db.executescript(SCHEMA + "".join(CASE_SCHEMA.format(table=t) for t in CASE_TABLES))
        self.db.commit()

    def _migrate_case_tables(self) -> None:
        """2026.11 이전 형식(본문을 압축하지 않고 '검색해 본 것만' 보관)의 표를 새 형식으로 옮긴다.

        Claude 창이 여러 개면 서버도 여러 개가 동시에 뜨므로, 전용 연결에서 잠그고 다시 확인한 뒤 옮긴다.
        """
        def is_old(conn: sqlite3.Connection, table: str) -> bool:
            return any(r[1] == "compact" for r in conn.execute(f"PRAGMA table_info({table})"))

        if not any(is_old(self.db, t) for t in CASE_TABLES):
            return
        conn = sqlite3.connect(self.path, timeout=60, isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            for table in CASE_TABLES:
                if not is_old(conn, table):
                    continue
                conn.execute(f"DROP TABLE IF EXISTS {table}_old")
                conn.execute(f"ALTER TABLE {table} RENAME TO {table}_old")
                conn.execute(CASE_SCHEMA.format(table=table))
                old = conn.execute(f"SELECT accnum, kinda, kindb, kindc, title, content FROM {table}_old")
                conn.executemany(self._upsert_sql(table), (
                    self._case_params(table, {"accnum": r[0], "kinda": r[1], "kindb": r[2], "kindc": r[3],
                                              "title": r[4], "noncontent": r[5]}, None, now_text())
                    for r in old.fetchall() if r[0]))
                conn.execute(f"DROP TABLE {table}_old")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    # ── meta ──────────────────────────────────────────────
    def get_meta(self, key: str, default: object = None) -> object:
        """meta 값(JSON) 읽기."""
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set_meta(self, key: str, value: object) -> None:
        """meta 값(JSON) 쓰기."""
        self.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                        (key, json.dumps(value, ensure_ascii=False)))
        self.db.commit()

    # ── 판례 ──────────────────────────────────────────────
    def precedent_count(self) -> int:
        """보관 중인 판례 건수."""
        return int(self.db.execute("SELECT COUNT(*) FROM precedent").fetchone()[0])

    def replace_precedents(self, rows: Iterable[dict[str, str]]) -> int:
        """판례 전체를 새 자료로 바꾼다(한 번에 바꿔서, 중간에 실패해도 기존 자료는 남음).

        이 저장소의 평소 연결(self.db)이 아니라 **전용 연결**에서 처리한다. 평소 연결은 여러 도구 호출이 함께 쓰므로,
        거기서 바꾸면 갱신 도중의 검색이 반쯤 바뀐 자료를 보거나 다른 저장(commit)이 끼어들어 일부만 확정될 수 있다.
        """
        conn = sqlite3.connect(self.path, timeout=60, isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM precedent")
            n = 0
            for r in rows:
                content = r.get("noncontent", "")
                conn.execute(
                    "INSERT INTO precedent(accnum, courtname, title, kinda, kindb, kindc, content, compact)"
                    " VALUES(?,?,?,?,?,?,?,?)",
                    (r.get("accnum", ""), r.get("courtname", ""), r.get("title", ""), r.get("kinda", ""),
                     r.get("kindb", ""), r.get("kindc", ""), content, compact(content)),
                )
                n += 1
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        self.checkpoint()
        return n

    def checkpoint(self) -> None:
        """갱신 때 생긴 임시 파일(-wal)을 본 파일에 합치고 비운다."""
        try:
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError:
            pass  # 다른 연결이 읽는 중이면 다음 기회에 정리됨

    def search_precedents(self, includes: list, excludes: list[str], kinda: str = "",
                          kindb: str = "", kindc: str = "", court: str = "", title: str = "",
                          offset: int = 0, limit: int = 10) -> tuple[int, list[sqlite3.Row]]:
        """판례 검색(본문 공백 무시 포함/제외 + 분류 조건). (총건수, 결과).

        includes 는 묶음 목록이다. 묶음 안의 낱말은 하나만 있으면 되고(또는), 묶음끼리는 모두 맞아야 한다(그리고).
        """
        where: list[str] = []
        args: list[object] = []
        for group in as_groups(includes):
            where.append("(" + " OR ".join("instr(compact, ?) > 0" for _ in group) + ")")
            args.extend(compact(t) for t in group)
        for t in excludes:
            where.append("instr(compact, ?) = 0")
            args.append(compact(t))
        for col, val in (("kinda", kinda), ("kindb", kindb), ("kindc", kindc)):
            if val:
                where.append(f"{col} = ?")
                args.append(val)
        if court:
            where.append("instr(courtname, ?) > 0")
            args.append(court)
        if title:
            where.append("instr(title, ?) > 0")
            args.append(title)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        total = int(self.db.execute(f"SELECT COUNT(*) FROM precedent{clause}", args).fetchone()[0])
        rows = self.db.execute(
            f"SELECT * FROM precedent{clause} ORDER BY id LIMIT ? OFFSET ?", [*args, limit, offset]
        ).fetchall()
        return total, rows

    def get_precedents(self, accnum: str) -> list[sqlite3.Row]:
        """사건번호로 판례 찾기(공백 무시, 같은 번호가 여러 법원에 있으면 모두).

        보관본의 사건번호는 '(창원)2018누10708', '사건2024구합55136' 처럼 앞머리가 붙은 것이 있다.
        그래서 앞머리(숫자가 아닌 글자)만 다른 경우까지 같은 사건으로 본다. 번호의 일부만 넣은 것
        (예: '2014구단36' → '2014구단360')은 다른 사건이므로 찾아 주지 않는다.
        """
        rows = self.db.execute("SELECT * FROM precedent WHERE accnum = ?", (accnum.strip(),)).fetchall()
        if rows:
            return rows
        core = case_core(accnum)
        if not core:
            return []
        like = "%" + core.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        candidates = self.db.execute(
            "SELECT * FROM precedent WHERE replace(accnum, ' ', '') LIKE ? ESCAPE '\\'", (like,)).fetchall()
        return [r for r in candidates if case_core(r["accnum"]) == core]

    # ── 결정서류(질병판정서·심사결정서) ─────────────────────
    @staticmethod
    def _upsert_sql(table: str) -> str:
        """결정서 한 건을 넣거나 덮어쓰는 SQL. sync_id 를 주지 않으면(검색하다 받은 것) 기존 표시를 지우지 않는다."""
        return (
            f"INSERT INTO {table}(accnum, kinda, kindb, kindc, title, year, head, sync_id, fetched_at, zc, z)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(accnum) DO UPDATE SET kinda=excluded.kinda, kindb=excluded.kindb, kindc=excluded.kindc,"
            " title=excluded.title, year=excluded.year, head=excluded.head,"
            " sync_id=COALESCE(excluded.sync_id, sync_id), fetched_at=excluded.fetched_at,"
            " zc=excluded.zc, z=excluded.z"
        )

    @staticmethod
    def _case_params(svc: str, r: dict[str, str], sync_id: str | None, stamp: str) -> tuple:
        """API 항목 한 건 → 표에 넣을 값."""
        content = r.get("noncontent", "") or ""
        accnum = compact(r.get("accnum", ""))
        raw = content.encode("utf-8")
        exact = needle(content)
        zc = None if quick_fold(raw) == exact else zlib.compress(exact, ZLIB_LEVEL)
        return (accnum, r.get("kinda", ""), r.get("kindb", ""), r.get("kindc", ""), r.get("title", ""),
                case_year(svc, accnum), head_of(content), sync_id, stamp, zc, zlib.compress(raw, ZLIB_LEVEL))

    def save_cases(self, svc: str, rows: Iterable[dict[str, str]], sync_id: str | None = None) -> int:
        """결정서를 보관한다(같은 사건번호는 새로 덮어씀). svc='jilbyeong'|'simsa'. 넣은 건수를 돌려준다.

        sync_id 는 전체 내려받기 한 번을 가리키는 표시다. 내려받기가 끝나면 그 표시가 없는 건(공단에서 사라진 건)을 지운다.
        """
        table = _case_table(svc)
        stamp = now_text()
        params = [self._case_params(svc, r, sync_id, stamp) for r in rows if compact(r.get("accnum", ""))]
        self.db.executemany(self._upsert_sql(table), params)
        self.db.commit()
        return len(params)

    def case_count(self, svc: str, sync_id: str | None = None) -> int:
        """보관 중인 결정서 건수(sync_id 를 주면 그 내려받기에서 받은 건수)."""
        table = _case_table(svc)
        if sync_id is None:
            return int(self.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        return int(self.db.execute(f"SELECT COUNT(*) FROM {table} WHERE sync_id = ?", (sync_id,)).fetchone()[0])

    def finish_case_sync(self, svc: str, sync_id: str) -> int:
        """전체 내려받기를 마무리한다: 이번에 받지 않은 건을 지우고 남은 건수를 돌려준다."""
        table = _case_table(svc)
        self.db.execute(f"DELETE FROM {table} WHERE sync_id IS NULL OR sync_id != ?", (sync_id,))
        self.db.commit()
        self.checkpoint()
        return self.case_count(svc)

    def archive_info(self, svc: str) -> dict | None:
        """결정서 전체 보관본의 내려받기 정보({at, ts, count, api_total}). 아직 다 받지 않았으면 None."""
        info = self.get_meta(f"{_case_table(svc)}_sync")
        return info if isinstance(info, dict) and info.get("count") else None

    @staticmethod
    def _case_dict(row: sqlite3.Row) -> dict[str, object]:
        """표의 한 줄 → 사전(본문은 풀어서 'content' 에)."""
        d = {k: row[k] for k in row.keys() if k not in ("z", "zc")}
        d["content"] = unpack(row["z"])
        return d

    def get_case(self, svc: str, accnum: str) -> dict[str, object] | None:
        """사건번호로 보관된 결정서 찾기."""
        row = self.db.execute(
            f"SELECT accnum, kinda, kindb, kindc, title, year, fetched_at, z FROM {_case_table(svc)} WHERE accnum = ?",
            (compact(accnum),)).fetchone()
        return self._case_dict(row) if row else None

    def get_cases(self, svc: str, accnums: list[str]) -> list[dict[str, object]]:
        """사건번호 여러 개를 준 순서대로 읽는다."""
        if not accnums:
            return []
        marks = ",".join("?" for _ in accnums)
        rows = self.db.execute(
            f"SELECT accnum, kinda, kindb, kindc, title, year, fetched_at, z FROM {_case_table(svc)}"
            f" WHERE accnum IN ({marks})", accnums).fetchall()
        found = {r["accnum"]: self._case_dict(r) for r in rows}
        return [found[a] for a in accnums if a in found]

    def scan_cases(self, svc: str, includes: list | None = None, excludes: list[str] | None = None,
                   head: list | None = None, head_excludes: list[str] | None = None,
                   title: str = "", kindb: str = "", kindc: str = "",
                   year_from: int | None = None, year_to: int | None = None) -> list[tuple[str, str]]:
        """보관본 전체를 훑어 조건에 맞는 (사건번호, 결과 분류) 목록을 최신순으로 돌려준다.

        - includes: 본문 묶음 목록(묶음 안은 '또는', 묶음끼리는 '그리고'). excludes: 본문에 있으면 빼는 낱말.
        - head·head_excludes: 주문(신청 상병) 부분에만 적용하는 묶음 목록과 제외어. title: 업종·사건명 일부. kindb·kindc: 정확히 일치.
        - 결과 분류(kinda)는 거르지 않고 함께 돌려준다 — 같은 조건에서 인정·불인정이 몇 건씩인지 세기 위해서다.
        전용 연결로 읽으므로 내려받기·다른 검색과 서로 막지 않는다.
        """
        table = _case_table(svc)
        inc = [[needle(t) for t in g] for g in as_groups(includes or [])]
        exc = [needle(t) for t in (excludes or [])]
        head_groups = [[fold(t) for t in g] for g in as_groups(head or [])]
        head_exc = [fold(t) for t in (head_excludes or [])]
        title_folded = fold(title)
        where: list[str] = []
        args: list[object] = []
        for col, val in (("kindb", kindb), ("kindc", kindc)):
            if val:
                where.append(f"{col} = ?")
                args.append(val)
        if year_from:
            where.append("year >= ?")
            args.append(int(year_from))
        if year_to:
            where.append("year <= ?")
            args.append(int(year_to))
        need_body = bool(inc or exc)
        sql = (f"SELECT accnum, kinda, year, title, head{', zc, z' if need_body else ''} FROM {table}"
               + (" WHERE " + " AND ".join(where) if where else ""))
        found: list[tuple[int, str, str]] = []
        conn = sqlite3.connect(self.path, timeout=60)
        try:
            for row in conn.execute(sql, args):
                if title_folded and title_folded not in fold(row[3] or ""):
                    continue
                if head_groups or head_exc:
                    head_text = row[4] or ""
                    if (not all(any(t in head_text for t in g) for g in head_groups)
                            or any(t in head_text for t in head_exc)):
                        continue
                if need_body:
                    if row[5] is not None:
                        body = zlib.decompress(row[5])
                    else:
                        body = quick_fold(zlib.decompress(row[6])) if row[6] else b""
                    if not all(any(t in body for t in g) for g in inc) or any(t in body for t in exc):
                        continue
                found.append((row[2] or 0, row[0], row[1] or ""))
        finally:
            conn.close()
        found.sort(reverse=True)   # 연도 최신순, 같은 연도에서는 번호 큰 순
        return [(accnum, kinda) for _, accnum, kinda in found]

    def code_counts(self, svc: str, col: str) -> list[tuple[str, int]]:
        """보관본의 분류 값별 건수(많은 순). col='kinda'|'kindb'|'kindc'|'year'."""
        if col not in ("kinda", "kindb", "kindc", "year"):
            raise ValueError(f"알 수 없는 분류: {col}")
        order = "v DESC" if col == "year" else "n DESC, v"
        rows = self.db.execute(
            f"SELECT {col} v, COUNT(*) n FROM {_case_table(svc)} GROUP BY {col} ORDER BY {order}").fetchall()
        return [(r["v"], int(r["n"])) for r in rows]

    # ── 공단 사이트 정보(판정번호·판정일·선고일 등) ─────────────
    def get_site_meta(self, source: str, case_key: str) -> dict | None:
        """보관된 공단 사이트 정보."""
        row = self.db.execute("SELECT value FROM site_meta WHERE source=? AND case_key=?",
                              (source, case_key)).fetchone()
        return json.loads(row["value"]) if row else None

    def set_site_meta(self, source: str, case_key: str, value: dict) -> None:
        """공단 사이트 정보 보관."""
        self.db.execute("INSERT OR REPLACE INTO site_meta(source, case_key, value, fetched_at) VALUES(?,?,?,?)",
                        (source, case_key, json.dumps(value, ensure_ascii=False), now_text()))
        self.db.commit()

    # ── 분류 코드 캐시 ──────────────────────────────────────
    def cached_codes(self, key: str, loader: Callable[[], list[str]]) -> list[str]:
        """분류 코드 목록을 하루 동안 보관해 두고 쓴다."""
        cached = self.get_meta(key)
        today = datetime.now().strftime("%Y-%m-%d")
        if isinstance(cached, dict) and cached.get("date") == today:
            return list(cached.get("codes", []))
        codes = loader()
        self.set_meta(key, {"date": today, "codes": codes})
        return codes
