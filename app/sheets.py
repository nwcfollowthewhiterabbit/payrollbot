from __future__ import annotations

import re
from dataclasses import dataclass
import logging
import random
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

import gspread
from gspread import utils as gutils
from gspread.exceptions import APIError
import pytz
from oauth2client.service_account import ServiceAccountCredentials

logger = logging.getLogger(__name__)


STATUS_PENDING = "На розгляді"
STATUS_APPROVED = "Погоджено"
STATUS_REJECTED = "Відхилено"
STATUS_TO_PAY = "До виплати"


class DuplicateSubmissionError(Exception):
    def __init__(self, submission: "Submission"):
        self.submission = submission
        super().__init__(f"Duplicate submission #{submission.number}")

# Column indexes (1-based) for the "Подані" sheet
COL_NUMBER = 1
COL_SUBMITTED_AT = 2
COL_NAME = 3
COL_SHIFT_DATE = 4
COL_HOURS = 5
COL_STATUS = 6
COL_SYSTEM_COMMENT = 7
COL_USER_COMMENT = 8
COL_NOTES = 9


@dataclass
class UserProfile:
    row: int
    name: str
    phone: str
    manager: str
    shift_hours: float
    rate: float
    overtime_rate: float


@dataclass
class Submission:
    row: int
    number: int
    submitted_at: datetime
    name: str
    shift_date: datetime
    hours: float
    overtime: float
    status: str
    system_comment: str
    user_comment: str


@dataclass
class PayoutEntry:
    shift_date: datetime
    name: str
    hours: float
    overtime: float
    regular_pay: float
    overtime_pay: float
    payout_week_start: datetime.date
    late: bool = False



class SheetsClient:
    def __init__(self, sheet_id: str, credentials_file: str, tz: str = "Europe/Kyiv"):
        scope = [
            "https://spreadsheets.google.com/feeds",
            "https://www.googleapis.com/auth/drive",
        ]
        credentials = ServiceAccountCredentials.from_json_keyfile_name(credentials_file, scope)
        self.client = gspread.authorize(credentials)
        self.sheet = self.client.open_by_key(sheet_id)
        self.tz = pytz.timezone(tz)
        self._users_cache_ttl = 30
        self._submissions_cache_ttl = 10
        self._users_cache: dict[str, object] = {"ts": None, "values": None}
        self._submissions_cache: dict[str, object] = {"ts": None, "values": None}

    @staticmethod
    def normalize_phone(phone: str) -> str:
        return re.sub(r"\D", "", phone)

    @staticmethod
    def _phones_match(stored: str, incoming: str) -> bool:
        # Сопоставляем по полному совпадению или по совпадению хвоста (если в таблице без кода страны).
        if not stored or not incoming:
            return False
        if stored == incoming:
            return True
        return incoming.endswith(stored) or stored.endswith(incoming)

    def _users_ws(self):
        return self.sheet.worksheet("Користувачі бота")

    def _submitted_ws(self):
        return self.sheet.worksheet("Подані")

    def _payout_ws(self):
        return self.sheet.worksheet("До виплати")

    def _get_users_values(self) -> List[List[str]]:
        now = datetime.now(self.tz)
        ts = self._users_cache.get("ts")
        values = self._users_cache.get("values")
        if ts is not None and values is not None:
            age = (now - ts).total_seconds()
            if age < self._users_cache_ttl:
                return values  # type: ignore[return-value]
        values = self._users_ws().get_all_values()
        self._users_cache = {"ts": now, "values": values}
        return values

    def _invalidate_users_cache(self) -> None:
        self._users_cache = {"ts": None, "values": None}

    def _get_submissions_values(self) -> List[List[str]]:
        now = datetime.now(self.tz)
        ts = self._submissions_cache.get("ts")
        values = self._submissions_cache.get("values")
        if ts is not None and values is not None:
            age = (now - ts).total_seconds()
            if age < self._submissions_cache_ttl:
                return values  # type: ignore[return-value]
        values = self._submitted_ws().get_all_values()
        self._submissions_cache = {"ts": now, "values": values}
        return values

    def _invalidate_submissions_cache(self) -> None:
        self._submissions_cache = {"ts": None, "values": None}

    def _with_retry(self, func, *args, **kwargs):
        for attempt in range(5):
            try:
                return func(*args, **kwargs)
            except APIError as exc:
                status = getattr(exc.response, "status_code", None)
                if status != 429 or attempt == 4:
                    raise
                delay = (2 ** attempt) + random.uniform(0, 0.5)
                time.sleep(delay)

    @staticmethod
    def _max_row_col_from_a1(cell_range: str) -> Tuple[int, int]:
        max_row = 0
        max_col = 0
        for cell_ref in re.findall(r"([A-Z]+)(\d+)", cell_range.upper()):
            row, col = gutils.a1_to_rowcol("".join(cell_ref))
            max_row = max(max_row, row)
            max_col = max(max_col, col)
        return max_row, max_col

    def _ensure_ws_size(self, ws, min_rows: int = 0, min_cols: int = 0) -> None:
        row_buffer = 100
        col_buffer = 5
        target_rows = ws.row_count
        target_cols = ws.col_count
        if min_rows > target_rows:
            target_rows = min_rows + row_buffer
        if min_cols > target_cols:
            target_cols = min_cols + col_buffer
        if target_rows != ws.row_count or target_cols != ws.col_count:
            logger.info(
                "Розширюємо лист '%s': %sx%s -> %sx%s",
                ws.title,
                ws.row_count,
                ws.col_count,
                target_rows,
                target_cols,
            )
            self._with_retry(ws.resize, rows=target_rows, cols=target_cols)

    def _used_row_count(self, ws) -> int:
        values = self._with_retry(ws.get_all_values)
        return len(values)

    def _ws_update_cell(self, ws, row: int, col: int, value: str) -> None:
        self._ensure_ws_size(ws, min_rows=row, min_cols=col)
        self._with_retry(ws.update_cell, row, col, value)

    def _ws_update(self, ws, cell_range: str, values, **kwargs) -> None:
        max_row, max_col = self._max_row_col_from_a1(cell_range)
        self._ensure_ws_size(ws, min_rows=max_row, min_cols=max_col)
        self._with_retry(ws.update, values=values, range_name=cell_range, **kwargs)

    def _ws_append_row(self, ws, values, **kwargs) -> None:
        used_rows = self._used_row_count(ws)
        self._ensure_ws_size(ws, min_rows=used_rows + 1, min_cols=len(values))
        self._with_retry(ws.append_row, values, **kwargs)

    def _ws_append_rows(self, ws, values, **kwargs) -> None:
        rows = list(values)
        if not rows:
            return
        used_rows = self._used_row_count(ws)
        self._ensure_ws_size(
            ws,
            min_rows=used_rows + len(rows),
            min_cols=max(len(row) for row in rows),
        )
        self._with_retry(ws.append_rows, rows, **kwargs)

    def _ws_batch_update(self, ws, data) -> None:
        max_row = 0
        max_col = 0
        for item in data:
            row, col = self._max_row_col_from_a1(item.get("range", ""))
            max_row = max(max_row, row)
            max_col = max(max_col, col)
        self._ensure_ws_size(ws, min_rows=max_row, min_cols=max_col)
        self._with_retry(ws.batch_update, data)

    def _ws_format(self, ws, cell_range: str, cell_format) -> None:
        self._with_retry(ws.format, cell_range, cell_format)

    def _ws_clear(self, ws) -> None:
        self._with_retry(ws.clear)



    def _users_header(self) -> List[str]:
        values = self._get_users_values()
        if not values:
            return []
        return values[0]

    def _ensure_telegram_id_col(self) -> int:
        header = self._users_header()
        candidates = {"telegram id", "telegram_id", "chat id", "chat_id"}
        for idx, name in enumerate(header, start=1):
            if name and name.strip().lower() in candidates:
                return idx
        ws = self._users_ws()
        col = len(header) + 1 if header else 1
        self._ws_update_cell(ws, 1, col, "Telegram ID")
        self._invalidate_users_cache()
        return col

    def upsert_telegram_id(self, row: int, telegram_id: int) -> None:
        try:
            col = self._ensure_telegram_id_col()
        except Exception:
            logger.exception("Не вдалося додати колонку Telegram ID")
            return
        ws = self._users_ws()
        self._ws_update_cell(ws, row, col, str(telegram_id))
        self._invalidate_users_cache()

    def get_telegram_id_by_name(self, name: str) -> Optional[int]:
        values = self._get_users_values()
        if not values:
            return None
        header = values[0]
        col = None
        candidates = {"telegram id", "telegram_id", "chat id", "chat_id"}
        for idx, h in enumerate(header):
            if h and h.strip().lower() in candidates:
                col = idx
                break
        if col is None:
            return None
        for row in values[1:]:
            if len(row) <= col:
                continue
            if row[0].strip() != name:
                continue
            val = row[col].strip()
            if not val:
                return None
            try:
                return int(val)
            except ValueError:
                return None
        return None
    def _ws_resize(self, ws, rows: int, cols: int) -> None:
        self._with_retry(ws.resize, rows=rows, cols=cols)

    def get_user_by_phone(self, phone: str) -> Optional[UserProfile]:
        phone_digits = self.normalize_phone(phone)
        values = self._get_users_values()
        for idx, row in enumerate(values[1:], start=2):  # skip header
            name, number, manager, shift_hours, prices = (row + ["", "", "", "", ""])[:5]
            stored = self.normalize_phone(number)
            if not stored:
                continue
            if not self._phones_match(stored, phone_digits):
                continue
            rate, overtime_rate = self._parse_prices(prices)
            hours = float(shift_hours or 0)
            return UserProfile(
                row=idx,
                name=name.strip(),
                phone=stored,
                manager=manager.strip(),
                shift_hours=hours,
                rate=rate,
                overtime_rate=overtime_rate,
            )
        return None

    def get_manager_names(self) -> List[str]:
        values = self._get_users_values()
        names: List[str] = []
        for row in values[1:]:
            manager = row[2] if len(row) > 2 else ""
            if manager.strip():
                names.append(manager.strip())
        return names

    def get_user_by_name(self, name: str) -> Optional[UserProfile]:
        values = self._get_users_values()
        for idx, row in enumerate(values[1:], start=2):
            full_name = row[0].strip() if len(row) > 0 else ""
            if full_name != name:
                continue
            number = row[1] if len(row) > 1 else ""
            manager = row[2] if len(row) > 2 else ""
            shift_hours = float(row[3]) if len(row) > 3 and row[3] else 0
            rate, overtime_rate = self._parse_prices(row[4] if len(row) > 4 else "")
            return UserProfile(
                row=idx,
                name=full_name,
                phone=self.normalize_phone(number),
                manager=manager,
                shift_hours=shift_hours,
                rate=rate,
                overtime_rate=overtime_rate,
            )
        return None

    def employees_for_manager(self, manager_name: str) -> List[UserProfile]:
        values = self._get_users_values()
        employees: List[UserProfile] = []
        for idx, row in enumerate(values[1:], start=2):
            name, number, manager, shift_hours, prices = (row + ["", "", "", "", ""])[:5]
            if manager.strip() != manager_name:
                continue
            rate, overtime_rate = self._parse_prices(prices)
            employees.append(
                UserProfile(
                    row=idx,
                    name=name.strip(),
                    phone=self.normalize_phone(number),
                    manager=manager.strip(),
                    shift_hours=float(shift_hours or 0),
                    rate=rate,
                    overtime_rate=overtime_rate,
                )
            )
        return employees

    def next_submission_number(self) -> int:
        numbers = self._submitted_ws().col_values(1)[1:]
        parsed = [int(n) for n in numbers if n.isdigit()]
        return max(parsed) + 1 if parsed else 1

    def append_submission(
        self,
        name: str,
        shift_date: datetime,
        hours: float,
        overtime: float,
        user_comment: str = "",
        system_comment: str = "",
        allow_duplicate: bool = False,
    ) -> Submission:
        if not allow_duplicate:
            duplicate = self._find_duplicate_submission(name, shift_date)
            if duplicate:
                raise DuplicateSubmissionError(duplicate)
        ws = self._submitted_ws()
        number = self.next_submission_number()
        now = datetime.now(self.tz)
        row = [
            number,  # Номер зміни
            now.strftime("%d.%m.%Y %H:%M"),  # Дата і час подачі
            name,  # ПІБ
            shift_date.strftime("%d.%m.%Y"),  # Дата зміни
            f"{hours}/{overtime}",  # Години/Овертайм
            STATUS_PENDING,  # Статус
            system_comment,  # Системний коментар
            user_comment,  # Коментар співробітника
            "",  # Дописи (дублі)
        ]
        self._ws_append_row(ws, row)
        values = ws.get_all_values()
        self._submissions_cache = {"ts": datetime.now(self.tz), "values": values}
        row_index = len(values)  # last row (after append)
        submission = Submission(
            row=row_index,
            number=number,
            submitted_at=now,
            name=name,
            shift_date=shift_date,
            hours=hours,
            overtime=overtime,
            status=STATUS_PENDING,
            system_comment=system_comment,
            user_comment=user_comment,
        )
        self._mark_duplicates(ws, submission)
        return submission

    def _find_duplicate_submission(self, name: str, shift_date: datetime) -> Optional[Submission]:
        self._invalidate_submissions_cache()
        target_date = shift_date.date() if hasattr(shift_date, "date") else shift_date
        if target_date.weekday() == 4:
            return None
        for submission in self.parse_submissions():
            if submission.name != name:
                continue
            if submission.shift_date.date() == target_date:
                return submission
        return None

    def parse_submissions(self) -> List[Submission]:
        values = self._get_submissions_values()
        submissions: List[Submission] = []
        for idx, row in enumerate(values[1:], start=2):
            original_len = len(row)
            row_extended = row + [""] * max(0, COL_NOTES - len(row))
            number = row_extended[COL_NUMBER - 1]
            submitted = row_extended[COL_SUBMITTED_AT - 1]
            name = row_extended[COL_NAME - 1]
            shift_date = row_extended[COL_SHIFT_DATE - 1]
            hours_cell = row_extended[COL_HOURS - 1]
            status = row_extended[COL_STATUS - 1]
            system_comment = row_extended[COL_SYSTEM_COMMENT - 1]
            user_comment = row_extended[COL_USER_COMMENT - 1] if original_len >= COL_NOTES else ""
            try:
                number_int = int(number)
            except ValueError:
                continue
            submitted_dt = self._parse_date(submitted, with_time=True)
            shift_dt = self._parse_date(shift_date, with_time=False)
            hours_val, overtime_val = self._parse_hours(hours_cell)
            submissions.append(
                Submission(
                    row=idx,
                    number=number_int,
                    submitted_at=submitted_dt,
                    name=name.strip(),
                    shift_date=shift_dt,
                    hours=hours_val,
                    overtime=overtime_val,
                    status=status or STATUS_PENDING,
                    system_comment=system_comment,
                    user_comment=user_comment,
                )
            )
        return submissions

    def list_user_submissions(
        self, name: str, allowed_statuses: Optional[List[str]] = None, days: Optional[int] = None
    ) -> List[Submission]:
        submissions = [s for s in self.parse_submissions() if s.name == name]
        if allowed_statuses:
            submissions = [s for s in submissions if s.status in allowed_statuses]
        if days is not None:
            cutoff = datetime.now(self.tz) - timedelta(days=days)
            submissions = [s for s in submissions if s.submitted_at >= cutoff]
        return submissions

    def pending_for_manager(self, manager_name: str) -> List[Submission]:
        employees = {emp.name for emp in self.employees_for_manager(manager_name)}
        if not employees:
            return []
        return [s for s in self.parse_submissions() if s.status == STATUS_PENDING and s.name in employees]

    def submission_by_row(self, row_index: int) -> Optional[Submission]:
        for submission in self.parse_submissions():
            if submission.row == row_index:
                return submission
        return None

    def update_submission_status(self, submission: Submission, status: str, comment: str = "") -> None:
        ws = self._submitted_ws()
        self._ws_update_cell(ws, submission.row, COL_STATUS, status)
        if comment:
            self._ws_update_cell(ws, submission.row, COL_SYSTEM_COMMENT, comment)
        self._invalidate_submissions_cache()

    def update_submissions_status_bulk(
        self, submissions: List[Submission], status: str, comment: str = ""
    ) -> None:
        if not submissions:
            return
        ws = self._submitted_ws()
        chunk_size = 200
        for offset in range(0, len(submissions), chunk_size):
            updates: List[dict] = []
            for sub in submissions[offset : offset + chunk_size]:
                if comment:
                    updates.append(
                        {"range": f"F{sub.row}:G{sub.row}", "values": [[status, comment]]}
                    )
                else:
                    updates.append({"range": f"F{sub.row}:F{sub.row}", "values": [[status]]})
            self._ws_batch_update(ws, updates)
        self._invalidate_submissions_cache()

    def append_payout(self, submission: Submission, user: UserProfile) -> None:
        hours = submission.hours
        overtime = submission.overtime
        regular_pay = round(hours * user.rate, 2)
        overtime_pay = round(overtime * user.overtime_rate, 2)
        total = regular_pay + overtime_pay
        ws = self._payout_ws()
        self._ws_append_row(
            ws,
            [
                submission.shift_date.strftime("%d.%m.%Y"),
                submission.name,
                f"{hours}/{overtime}",
                f"{user.rate}/{user.overtime_rate}",
                f"{regular_pay}/{overtime_pay}",
                total,
            ],
        )

    def append_payouts_bulk(self, rows: List[List[object]]) -> None:
        if not rows:
            return
        ws = self._payout_ws()
        self._ws_append_rows(ws, rows)

    def approved_submissions(self) -> List[Submission]:
        return [s for s in self.parse_submissions() if s.status == STATUS_APPROVED]

    def update_manager_sheets(self) -> None:
        now = datetime.now(self.tz)
        users = self._get_users_values()
        employees_by_manager: Dict[str, List[str]] = {}
        manager_by_employee: Dict[str, str] = {}
        for row in users[1:]:
            name = row[0].strip() if len(row) > 0 else ""
            manager = row[2].strip() if len(row) > 2 else ""
            if not name or not manager:
                continue
            manager_by_employee[name] = manager
            employees_by_manager.setdefault(manager, []).append(name)
        if not employees_by_manager:
            logger.info("Оновлення вкладок керівників: немає даних про керівників.")
            return
        manager_sheets = self._ensure_manager_sheets(sorted(employees_by_manager.keys()))
        payouts = self._load_payouts(manager_by_employee)
        updated = 0
        for manager, employees in employees_by_manager.items():
            entries = payouts.get(manager, {})
            self._write_manager_sheet(manager_sheets[manager], employees, entries, now)
            updated += 1
        total_rows = sum(len(values) for values in payouts.values())
        logger.info(
            "Оновлення вкладок керівників: %s вкладок, %s співробітників.",
            updated,
            total_rows,
        )

    def _ensure_manager_sheets(self, managers: List[str]):
        base_titles = {"Користувачі бота", "Подані", "До виплати", }
        worksheets = self.sheet.worksheets()
        by_title = {ws.title: ws for ws in worksheets}
        manager_sheets = {}
        missing = []
        for name in managers:
            if name in by_title:
                manager_sheets[name] = by_title[name]
                continue
            alt = next((ws for title, ws in by_title.items() if title.lower() == name.lower()), None)
            if alt:
                self._with_retry(alt.update_title, name)
                manager_sheets[name] = alt
                by_title[name] = alt
                continue
            missing.append(name)
        extras = [ws for title, ws in by_title.items() if title not in base_titles and title not in managers]
        if len(missing) == 1 and len(extras) == 1:
            extra = extras[0]
            target = missing[0]
            self._with_retry(extra.update_title, target)
            manager_sheets[target] = extra
            missing = []
        for name in missing:
            ws = self._with_retry(self.sheet.add_worksheet, title=name, rows=200, cols=20)
            manager_sheets[name] = ws
        return manager_sheets

    def _load_payouts(self, manager_by_employee: Dict[str, str]):
        # Always derive manager sheets from submissions to honor submission-time rules.
        return self._load_payouts_from_submissions(manager_by_employee)

    def _load_payouts_from_submissions(self, manager_by_employee: Dict[str, str]):
        payouts: Dict[str, Dict[str, Dict[tuple[datetime.date, datetime.date], PayoutEntry]]] = {}
        submissions = [
            s
            for s in self.parse_submissions()
            if s.status in (STATUS_APPROVED, STATUS_TO_PAY)
        ]
        for sub in submissions:
            manager = manager_by_employee.get(sub.name)
            if not manager:
                continue
            profile = self.get_user_by_name(sub.name)
            if not profile:
                continue
            regular_pay = round(sub.hours * profile.rate, 2)
            overtime_pay = round(sub.overtime * profile.overtime_rate, 2)
            week_start = self._week_start(sub.shift_date.date())
            week_end_dt = self.tz.localize(
                datetime.combine(week_start + timedelta(days=6), datetime.min.time()).replace(
                    hour=10, minute=0, second=0, microsecond=0
                )
            )
            late = sub.submitted_at >= week_end_dt
            payout_week_start = week_start + timedelta(days=7) if late else week_start
            entry = PayoutEntry(
                shift_date=sub.shift_date,
                name=sub.name,
                hours=sub.hours,
                overtime=sub.overtime,
                regular_pay=regular_pay,
                overtime_pay=overtime_pay,
                payout_week_start=payout_week_start,
                late=late,
            )
            self._merge_payout_entry(payouts, manager, entry)
        return payouts

    @staticmethod
    def _merge_payout_entry(
        payouts: Dict[str, Dict[str, Dict[tuple[datetime.date, datetime.date], PayoutEntry]]],
        manager: str,
        entry: PayoutEntry,
    ) -> None:
        by_manager = payouts.setdefault(manager, {})
        by_employee = by_manager.setdefault(entry.name, {})
        key = (entry.payout_week_start, entry.shift_date.date())
        existing = by_employee.get(key)
        if existing:
            existing.hours += entry.hours
            existing.overtime += entry.overtime
            existing.regular_pay += entry.regular_pay
            existing.overtime_pay += entry.overtime_pay
        else:
            by_employee[key] = entry

    def _write_manager_sheet(
        self,
        ws,
        employees: List[str],
        entries: Dict[str, Dict[tuple[datetime.date, datetime.date], PayoutEntry]],
        now: datetime,
    ) -> None:
        if not employees:
            self._ws_clear(ws)
            return
        employees = self._merge_employees([], employees)
        open_week_start = self._current_open_week_start(now)

        entries_by_employee_week: Dict[str, Dict[datetime.date, List[PayoutEntry]]] = {}
        payout_week_starts: List[datetime.date] = []
        for employee, by_key in entries.items():
            for entry in by_key.values():
                entries_by_employee_week.setdefault(employee, {}).setdefault(entry.payout_week_start, []).append(entry)
                payout_week_starts.append(entry.payout_week_start)

        week_starts = self._week_sequence_by_payout(payout_week_starts, open_week_start)
        if not week_starts:
            return

        week_extra_rows: Dict[datetime.date, int] = {}
        for week_start in week_starts:
            week_dates = {week_start + timedelta(days=offset) for offset in range(7)}
            max_extras = 0
            for employee in employees:
                entries_week = entries_by_employee_week.get(employee, {}).get(week_start, [])
                extras = [e for e in entries_week if e.shift_date.date() not in week_dates or e.late]
                if len(extras) > max_extras:
                    max_extras = len(extras)
            week_extra_rows[week_start] = max_extras

        block_starts: Dict[datetime.date, int] = {}
        total_rows = 0
        for week_start in week_starts:
            block_starts[week_start] = total_rows
            total_rows += 12 + week_extra_rows[week_start]

        rows = total_rows
        cols = max(1, len(employees) * 4 - 1)
        self._ws_resize(ws, rows=rows, cols=cols)
        self._ws_clear(ws)

        updates = []
        late_formats: List[str] = []
        for week_start in week_starts:
            block_start = block_starts[week_start]
            extras_count = week_extra_rows[week_start]
            week_dates = [week_start + timedelta(days=offset) for offset in range(7)]
            week_date_set = set(week_dates)
            for emp_idx, employee in enumerate(employees):
                col = emp_idx * 4
                block_height = 12 + extras_count
                block_values = [["", "", ""] for _ in range(block_height)]
                block_values[0][0] = "-"
                block_values[0][1] = employee
                block_values[1][0] = "дата"
                block_values[1][1] = "зміна/овертайм годин"
                block_values[1][2] = "зміна/овертайм грн"

                entries_week = entries_by_employee_week.get(employee, {}).get(week_start, [])
                entries_week = sorted(entries_week, key=lambda e: e.shift_date)
                entry_map = {e.shift_date.date(): e for e in entries_week if e.shift_date.date() in week_date_set and not e.late}
                late_entries = [e for e in entries_week if e.shift_date.date() not in week_date_set or e.late]

                total_hours = 0.0
                total_overtime = 0.0
                total_regular = 0.0
                total_overtime_pay = 0.0

                for idx, day in enumerate(week_dates):
                    row = 2 + idx
                    block_values[row][0] = day.strftime("%d.%m.%Y")
                    entry = entry_map.get(day)
                    if not entry:
                        continue
                    total_hours += entry.hours
                    total_overtime += entry.overtime
                    total_regular += entry.regular_pay
                    total_overtime_pay += entry.overtime_pay
                    block_values[row][1] = self._format_pair(entry.hours, entry.overtime, decimals=1)
                    block_values[row][2] = self._format_pair(entry.regular_pay, entry.overtime_pay, decimals=2)

                extra_start = 9
                for offset, entry in enumerate(late_entries):
                    row = extra_start + offset
                    if row >= block_height:
                        break
                    block_values[row][0] = entry.shift_date.strftime("%d.%m.%Y")
                    block_values[row][1] = self._format_pair(entry.hours, entry.overtime, decimals=1)
                    block_values[row][2] = self._format_pair(entry.regular_pay, entry.overtime_pay, decimals=2)
                    total_hours += entry.hours
                    total_overtime += entry.overtime
                    total_regular += entry.regular_pay
                    total_overtime_pay += entry.overtime_pay
                    abs_row = block_start + row + 1
                    start_cell = gutils.rowcol_to_a1(abs_row, col + 1)
                    end_cell = gutils.rowcol_to_a1(abs_row, col + 3)
                    late_formats.append(f"{start_cell}:{end_cell}")

                totals_row = 9 + extras_count
                total_row = 10 + extras_count
                block_values[totals_row][0] = "Всього за тиждень"
                block_values[totals_row][1] = self._format_pair(total_hours, total_overtime, decimals=1)
                block_values[totals_row][2] = self._format_pair(total_regular, total_overtime_pay, decimals=2)
                block_values[total_row][0] = "Разом"
                block_values[total_row][2] = self._format_number(
                    total_regular + total_overtime_pay, decimals=2, force_decimal=False
                )

                start_cell = gutils.rowcol_to_a1(block_start + 1, col + 1)
                end_cell = gutils.rowcol_to_a1(block_start + block_height, col + 3)
                updates.append({"range": f"{start_cell}:{end_cell}", "values": block_values})
        self._ws_batch_update(ws, updates)
        if late_formats:
            for cell_range in late_formats:
                self._ws_format(
                    ws,
                    cell_range,
                    {
                        "backgroundColor": {"red": 1, "green": 0.9, "blue": 0.6},
                        "textFormat": {"bold": True},
                    },
                )

    def _extract_employees(self, values: List[List[str]]) -> List[str]:
        if not values:
            return []
        row = values[0]
        if not any(cell.strip() for cell in row) and len(values) > 1:
            row = values[1]
        employees = []
        for idx, cell in enumerate(row):
            if cell.strip():
                employees.append(cell.strip())
        return employees

    @staticmethod
    def _merge_employees(existing: List[str], current: List[str]) -> List[str]:
        merged = []
        seen = set()
        for name in existing + current:
            if not name or name in seen:
                continue
            merged.append(name)
            seen.add(name)
        return merged

    def _extract_week_blocks(self, values: List[List[str]]) -> Dict[datetime.date, int]:
        blocks: Dict[datetime.date, int] = {}
        if not values:
            return blocks
        for idx, row in enumerate(values, start=1):
            if row and row[0].strip().lower() == "дата":
                block_start = idx - 1
                date_row_idx = block_start + 2
                if date_row_idx - 1 >= len(values):
                    continue
                date_cell = values[date_row_idx - 1][0] if values[date_row_idx - 1] else ""
                try:
                    week_start = datetime.strptime(date_cell.strip(), "%d.%m.%Y").date()
                except ValueError:
                    continue
                blocks[week_start] = block_start
        return blocks

    def _week_sequence(
        self,
        existing_blocks: Dict[datetime.date, int],
        entries: Dict[str, Dict[datetime.date, PayoutEntry]],
        open_week_start: datetime.date,
    ) -> List[datetime.date]:
        weeks = sorted(existing_blocks.keys()) if existing_blocks else []
        all_dates: List[datetime.date] = []
        for employee_entries in entries.values():
            all_dates.extend(list(employee_entries.keys()))
        if not all_dates and not weeks:
            weeks = [open_week_start]
        elif all_dates:
            first_week = self._week_start(min(all_dates))
            current = first_week
            while current <= open_week_start:
                if current not in weeks:
                    weeks.append(current)
                current = current + timedelta(days=7)
        if open_week_start not in weeks:
            weeks.append(open_week_start)
        return sorted(weeks)

    def _week_sequence_by_payout(
        self,
        payout_week_starts: List[datetime.date],
        open_week_start: datetime.date,
    ) -> List[datetime.date]:
        if not payout_week_starts:
            return [open_week_start]
        first_week = min(payout_week_starts)
        weeks: List[datetime.date] = []
        current = first_week
        while current <= open_week_start:
            weeks.append(current)
            current = current + timedelta(days=7)
        for week_start in payout_week_starts:
            if week_start not in weeks:
                weeks.append(week_start)
        if open_week_start not in weeks:
            weeks.append(open_week_start)
        return sorted(weeks)

    def _current_open_week_start(self, now: datetime) -> datetime.date:
        week_start = self._week_start(now.date())
        week_end_dt = self.tz.localize(
            datetime.combine(week_start + timedelta(days=6), datetime.min.time()).replace(
                hour=10, minute=0, second=0, microsecond=0
            )
        )
        if now >= week_end_dt:
            return self._week_start(now.date() + timedelta(days=1))
        return week_start

    def _is_week_closed(self, week_start: datetime.date, open_week_start: datetime.date, now: datetime) -> bool:
        if week_start < open_week_start:
            return True
        if week_start > open_week_start:
            return False
        week_end_dt = self.tz.localize(
            datetime.combine(week_start + timedelta(days=6), datetime.min.time()).replace(
                hour=10, minute=0, second=0, microsecond=0
            )
        )
        return now >= week_end_dt

    def _copy_existing_block(
        self,
        target: List[List[str]],
        existing: List[List[str]],
        existing_blocks: Dict[datetime.date, int],
        employee: str,
        week_start: datetime.date,
        target_block_start: int,
        target_col: int,
        require_totals: bool,
    ) -> bool:
        if week_start not in existing_blocks:
            return False
        block_start = existing_blocks[week_start]
        if len(existing) <= block_start:
            return False
        if len(existing) < 2:
            return False
        header_row = existing[block_start - 1]
        col_idx = None
        for idx, cell in enumerate(header_row):
            if cell.strip() == employee:
                col_idx = idx - 1
                break
        if col_idx is None or col_idx < 0:
            return False
        if require_totals:
            totals_row_idx = block_start + 9
            if totals_row_idx - 1 >= len(existing):
                return False
            totals_row = existing[totals_row_idx - 1]
            sum_cells = []
            for offset in range(1, 3):
                idx = col_idx + offset
                if 0 <= idx < len(totals_row):
                    sum_cells.append(totals_row[idx].strip())
            if not any(sum_cells):
                return False
        for offset in range(0, 11):
            row_idx = block_start + offset
            target_row = target_block_start + offset
            if row_idx - 1 >= len(existing) or target_row >= len(target):
                continue
            source_row = existing[row_idx - 1]
            for col_offset in range(3):
                src_idx = col_idx + col_offset
                if src_idx < 0 or src_idx >= len(source_row):
                    continue
                target[target_row][target_col + col_offset] = source_row[src_idx]
        return True

    def _week_start(self, date_value: datetime.date) -> datetime.date:
        weekday = date_value.weekday()
        days_to_friday = (4 - weekday) % 7
        week_end = date_value + timedelta(days=days_to_friday)
        return week_end - timedelta(days=6)

    @staticmethod
    def _format_number(value: float, decimals: int, force_decimal: bool) -> str:
        text = f"{value:.{decimals}f}"
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        if force_decimal and "." not in text:
            text = f"{text}.0"
        return text

    def _format_pair(self, first: float, second: float, decimals: int) -> str:
        return (
            f"{self._format_number(first, decimals, force_decimal=True)}"
            f"/{self._format_number(second, decimals, force_decimal=True)}"
        )

    @staticmethod
    def _parse_prices(prices: str) -> Tuple[float, float]:
        if not prices:
            return 0.0, 0.0
        parts = prices.replace(",", ".").split("/")
        rate = float(parts[0]) if parts and parts[0] else 0.0
        overtime = float(parts[1]) if len(parts) > 1 and parts[1] else 0.0
        return rate, overtime

    @staticmethod
    def _parse_hours(cell: str) -> Tuple[float, float]:
        if not cell:
            return 0.0, 0.0
        parts = cell.split("/")
        hours = float(parts[0]) if parts and parts[0] else 0.0
        overtime = float(parts[1]) if len(parts) > 1 and parts[1] else 0.0
        return hours, overtime

    def _mark_duplicates(self, ws, new_submission: Submission) -> None:
        """
        Если уже есть заявка того же користувача на ту же дату, отметить ячейки в колонке 'Дописи'
        текстом с номером дублирующей смены и подсветкой оранжевым.
        """
        values = self._get_submissions_values()
        duplicates: List[Tuple[int, int]] = []  # (row_index, number)
        for idx, row in enumerate(values[1:], start=2):
            if idx == new_submission.row:
                continue
            number_cell = row[COL_NUMBER - 1] if len(row) >= COL_NUMBER else ""
            name_cell = row[COL_NAME - 1].strip() if len(row) >= COL_NAME else ""
            date_cell = row[COL_SHIFT_DATE - 1] if len(row) >= COL_SHIFT_DATE else ""
            if name_cell != new_submission.name:
                continue
            shift_dt = self._parse_date(date_cell, with_time=False).date()
            new_shift_date = new_submission.shift_date
            if hasattr(new_shift_date, "date"):
                new_shift_date = new_shift_date.date()
            if shift_dt == new_shift_date:
                try:
                    num_val = int(number_cell)
                except ValueError:
                    continue
                duplicates.append((idx, num_val))
        if not duplicates:
            return
        other_numbers = ", ".join(f"#{n}" for _, n in duplicates)
        note_text_new = f"Дубль: {other_numbers}"
        self._update_note(ws, new_submission.row, new_submission.number, note_text_new, highlight=True)
        for dup_row, dup_num in duplicates:
            note_text = f"Дубль: #{new_submission.number}"
            self._update_note(ws, dup_row, dup_num, note_text, highlight=True)

    def _update_note(self, ws, row: int, number: int, text: str, highlight: bool = False) -> None:
        self._ws_update_cell(ws, row, COL_NOTES, text)
        if highlight:
            a1 = gutils.rowcol_to_a1(row, COL_NOTES)
            self._ws_format(
                ws,
                a1,
                {
                    "backgroundColor": {"red": 1, "green": 0.8, "blue": 0.4},
                    "textFormat": {"bold": True},
                },
            )

    def _parse_date(self, value: str, with_time: bool) -> datetime:
        fmt = "%d.%m.%Y %H:%M" if with_time else "%d.%m.%Y"
        try:
            dt = datetime.strptime(value, fmt)
        except ValueError:
            dt = datetime.now(self.tz)
        return self.tz.localize(dt) if dt.tzinfo is None else dt
