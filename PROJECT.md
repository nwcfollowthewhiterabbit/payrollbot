# Payroll Telegram Bot - Project Notes (for AI)

## Purpose
Telegram bot for submitting work shifts and overtime, with approvals by managers, backed by Google Sheets.

## Core Features
- User auth via Telegram contact phone; matches sheet Користувачі бота.
- Employee actions:
  - Submit shift (date -> hours/overtime -> optional comment -> confirm).
  - Friday overtime (select recent Friday -> hours -> optional comment -> confirm).
  - Cancel submission (pending only, within 7 days).
  - Waiting list (pending/rejected within 7 days).
- Manager actions:
  - Review pending submissions for their employees.
  - Approve/reject; approved entries go to payout sheet.
  - View employee list; open Google Sheet link.

## Data Model (Sheets)
Sheets in Google Spreadsheet:
- Користувачі бота: columns [ПІБ, Номер, Керівник, К-сть годин, Ставка/Овер]
- Подані: columns [№, SubmittedAt, Name, ShiftDate, Hours/Overtime, Status, SystemComment, UserComment, Notes]
- До виплати: payout records
- Інтервально: periodic summary records

## Business Logic / Formulas
- Shift hours/overtime entry:
  - full -> hours = profile.shift_hours, overtime = 0
  - +N -> hours = profile.shift_hours, overtime = N
  - -N -> hours = max(profile.shift_hours - N, 0), overtime = 0
- Friday overtime:
  - hours = 0, overtime = selected +N
- Optional overtime for partial shifts:
  - If user chose negative hours, allow selecting overtime +1..+10 on confirm screen.
- Submission status lifecycle:
  - New submissions => STATUS_PENDING
  - Manager approves => STATUS_APPROVED and payout record created
  - Manager rejects or user cancels => STATUS_REJECTED
  - Interval payout job marks entries STATUS_TO_PAY

## UI Flow (Employee)
1) /start -> request contact if not authorized.
2) Подати зміну -> choose date (last 7 days) -> choose hours.
3) If negative hours chosen, confirm screen offers Додати переробку.
4) Optional comment -> confirm -> record appended to Подані.

## UI Flow (Friday Overtime)
1) Переробка Пт -> choose recent Friday -> choose overtime +1..+10 -> optional comment -> confirm.

## Manager Review
- В очікуванні -> shows table with entries from employees (matched by manager name in users sheet), sorted alphabetically by employee name, then by shift date and submission number.
- Toggle reject per row, then approve all.
- Approved entries append payout; rejected update status.

## Scheduled Job
- Interval payout runs every Friday at 10:00 (local timezone), collects approved submissions and writes to Інтервально.

## Runtime
- Python 3.11, aiogram 3.x, gspread.
- Settings via .env: TELEGRAM_BOT_TOKEN, GOOGLE_SHEET_ID, GOOGLE_CREDENTIALS_FILE, TZ.
- Dockerized via docker-compose.

## Notes
- Logs are DEBUG (see logging.basicConfig in app/main.py).
- Main bot code: app/main.py; Sheets integration: app/sheets.py.

## Documentation Discipline
- After every bot change, update GitHub so the repository matches the real project state on the server.
- Update documentation when logic, workflows, business rules, statuses, or integrations change.
- Document not only what changed, but also why it changed and what process changed for users or managers.
- Keep README and root markdown notes current enough that the real bot workflow can be understood from GitHub.

## Recent Process Change
- On 2026-03-19, Friday duplicate blocking was relaxed.
- Reason: users may first submit a Friday shift and later submit a separate Friday overtime request for the same date.
- Current rule: Friday submissions may exist more than once for the same employee and date; non-Friday dates still use duplicate blocking.

## 2026-05-23 Sheet Capacity Fix
- User-reported issue: submissions stopped when a Google Sheets tab ran out of available rows.
- Change: all low-level worksheet write helpers now ensure the target tab has enough rows and columns before append, cell update, range update, or batch update operations.
- Reason: Google Sheets append/update calls can fail when the visible grid is full, so the bot must grow the sheet proactively instead of relying on manual row creation.
- Workflow impact: employees continue submitting shifts normally; managers continue approving normally; admins no longer need to manually add rows when the `Подані`, `До виплати`, user, or manager tabs reach their current grid limits.

## 2026-06-17 Manager Pending Sort
- User-reported issue: managers found the pending approval list hard to scan when employee names followed sheet insertion order.
- Change: the `В очікуванні` approval list is now sorted alphabetically by employee name, then by shift date and submission number.
- Workflow impact: approval and rejection buttons still work the same way; only the display order of pending submissions changed.
