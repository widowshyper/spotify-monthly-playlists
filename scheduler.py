"""Recurring automatic sync via Windows Task Scheduler.

The app registers a per-user scheduled task that runs `<app> --auto` every N
hours/days/weeks/months. Because Task Scheduler owns the timer, it keeps working
while the app is closed, and (via StartWhenAvailable) catches up on runs missed
while the PC was off.

The task is defined with Task Scheduler XML rather than plain `schtasks` flags,
because only the XML form can set StartWhenAvailable, the battery options and
"don't start a second copy".
"""

from __future__ import annotations

import calendar
import csv
import io
import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path

import config

TASK_NAME = r"SpotifyMonthlyPlaylists\Auto Sync"
UNITS = ["hours", "days", "weeks", "months"]
MONTH_INTERVALS = (1, 2, 3, 4, 6, 12)  # must divide the year evenly
MAX_EVERY = {"hours": 23, "days": 365, "weeks": 52, "months": 12}

_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"
_MONTHS = ["January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December"]
_WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW


class ScheduleError(Exception):
    pass


@dataclass(frozen=True)
class Schedule:
    every: int = 1
    unit: str = "days"
    at: str = "09:00"  # local time HH:MM; for hours, the first run time
    weekday: int | None = None  # weeks only: 0=Monday; fixed by resolved() when saved
    month_day: str = "1"  # months only: "1".."28", or "last" for the last day of the month
    start: str | None = None  # "YYYY-MM-DD": no run before this date (picked in the calendar); None = from today

    def resolved(self, now: datetime | None = None) -> "Schedule":
        """Pin down the weekday for weekly schedules (the weekday of the first run)."""
        if self.unit == "weeks" and (self.weekday is None or self.start is not None):
            return replace(self, weekday=next_start(self, now).weekday())
        return self

    def validate(self) -> None:
        if self.unit not in UNITS:
            raise ScheduleError(f"Unknown unit '{self.unit}'.")
        if not isinstance(self.every, int) or self.every < 1 or self.every > MAX_EVERY[self.unit]:
            raise ScheduleError(f"Enter a number from 1 to {MAX_EVERY[self.unit]} for {self.unit}.")
        if self.unit == "months" and self.every not in MONTH_INTERVALS:
            raise ScheduleError("For months, choose 1, 2, 3, 4, 6 or 12 (so it repeats evenly each year).")
        if self.weekday is not None and self.weekday not in range(7):
            raise ScheduleError("Invalid weekday.")
        if self.month_day != "last" and not (self.month_day.isdigit() and 1 <= int(self.month_day) <= 28):
            raise ScheduleError("Choose a day from the 1st to the 28th, or the last day of the month.")
        if self.start is not None:
            parse_date(self.start)
        parse_time(self.at)

    def describe(self, now: datetime | None = None) -> str:
        n = self.every
        if self.unit == "hours":
            return f"every hour (from {self.at})" if n == 1 else f"every {n} hours (from {self.at})"
        if self.unit == "days":
            return f"every day at {self.at}" if n == 1 else f"every {n} days at {self.at}"
        if self.unit == "weeks":
            day = _WEEKDAYS[self.resolved(now).weekday]
            return f"every {day} at {self.at}" if n == 1 else f"every {n} weeks on {day} at {self.at}"
        day = day_label(self.month_day)
        return f"on the {day} of every month at {self.at}" if n == 1 else f"on the {day} of every {n} months at {self.at}"

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict | None) -> "Schedule":
        if not d:
            return cls()
        try:
            wd = d.get("weekday")
            md = str(d.get("month_day", "1")).strip().lower()
            if md != "last" and not (md.isdigit() and 1 <= int(md) <= 28):
                md = "1"  # unreadable value: fall back to the 1st rather than crash the GUI
            start = d.get("start")
            try:
                start = None if start is None else parse_date(str(start)).isoformat()
            except ScheduleError:
                start = None
            return cls(int(d.get("every", 1)), str(d.get("unit", "days")), str(d.get("at", "09:00")),
                       None if wd is None else int(wd), md, start)
        except (TypeError, ValueError):
            return cls()


@dataclass
class TaskStatus:
    exists: bool
    status: str = ""
    next_run: str = ""
    last_run: str = ""
    last_result: str = ""


def is_supported() -> bool:
    return sys.platform == "win32"


def parse_time(value: str) -> tuple[int, int]:
    try:
        hh, mm = value.strip().split(":")
        h, m = int(hh), int(mm)
    except (ValueError, AttributeError):
        raise ScheduleError("Enter the time as HH:MM, e.g. 09:00.") from None
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ScheduleError("Enter the time as HH:MM, e.g. 09:00.")
    return h, m


def parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value.strip())
    except (ValueError, AttributeError):
        raise ScheduleError("Choose a valid start date.") from None


def next_start(schedule: Schedule, now: datetime | None = None) -> datetime:
    """The first run: the earliest HH:MM that is after `now`, on or after the start date,
    and (for monthly schedules) on the chosen day of the month."""
    now = now or datetime.now()
    h, m = parse_time(schedule.at)
    day = now.date()
    if schedule.start is not None:
        day = max(day, parse_date(schedule.start))
    for _ in range(400):  # monthly needs at most ~62 days; guards against a bad loop
        run = datetime.combine(day, time(h, m))
        on_day = schedule.unit != "months" or day.day == run_day(day.year, day.month, schedule.month_day)
        if on_day and run > now:
            return run
        day += timedelta(days=1)
    raise ScheduleError("Could not work out the first run date.")


def ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def day_label(month_day: str) -> str:
    """'1' -> '1st', 'last' -> 'last day'."""
    return "last day" if month_day == "last" else ordinal(int(month_day))


def run_day(year: int, month: int, month_day: str) -> int:
    """The calendar day a monthly schedule runs on in that month."""
    return calendar.monthrange(year, month)[1] if month_day == "last" else int(month_day)


def month_list(every: int, first: int) -> list[int]:
    """Months (1-12) the task runs in: every `every` months, starting with month `first`."""
    return sorted({(first - 1 + k * every) % 12 + 1 for k in range(12 // every)})


def launch_command() -> tuple[str, str, str]:
    """(program, arguments, working dir) that starts this app in --auto mode."""
    if getattr(sys, "frozen", False):  # PyInstaller exe
        exe = Path(sys.executable).resolve()
        return str(exe), "--auto", str(exe.parent)
    main_py = Path(__file__).resolve().with_name("main.py")
    py = Path(sys.executable)
    pyw = py.with_name("pythonw.exe")  # no console window flashing up
    return str(pyw if pyw.exists() else py), f'"{main_py}" --auto', str(main_py.parent)


def build_task_xml(
    schedule: Schedule,
    command: str,
    arguments: str,
    workdir: str,
    now: datetime | None = None,
    enabled: bool = True,
) -> str:
    """Task Scheduler 1.2 XML for the given schedule. Pure; no system access."""
    schedule.validate()
    now = now or datetime.now()
    schedule = schedule.resolved(now)
    start = next_start(schedule, now)

    ET.register_namespace("", _NS)

    def el(parent, tag, text=None):
        e = ET.SubElement(parent, f"{{{_NS}}}{tag}")
        if text is not None:
            e.text = text
        return e

    task = ET.Element(f"{{{_NS}}}Task", {"version": "1.2"})
    reg = el(task, "RegistrationInfo")
    el(reg, "Description", f"Spotify Monthly Playlists: sync last month's and this month's playlists, {schedule.describe(now)}.")

    triggers = el(task, "Triggers")
    if schedule.unit == "hours":
        trig = el(triggers, "TimeTrigger")
        rep = el(trig, "Repetition")
        el(rep, "Interval", f"PT{schedule.every}H")
        el(rep, "StopAtDurationEnd", "false")
        el(trig, "StartBoundary", start.strftime("%Y-%m-%dT%H:%M:%S"))
        el(trig, "Enabled", "true")
    else:
        trig = el(triggers, "CalendarTrigger")
        el(trig, "StartBoundary", start.strftime("%Y-%m-%dT%H:%M:%S"))
        el(trig, "Enabled", "true")
        if schedule.unit == "days":
            el(el(trig, "ScheduleByDay"), "DaysInterval", str(schedule.every))
        elif schedule.unit == "weeks":
            by_week = el(trig, "ScheduleByWeek")
            el(by_week, "WeeksInterval", str(schedule.every))
            el(el(by_week, "DaysOfWeek"), _WEEKDAYS[schedule.weekday])
        else:
            by_month = el(trig, "ScheduleByMonth")
            # "Last" is Task Scheduler's own last-day-of-month value (handles 28-31 day months)
            el(el(by_month, "DaysOfMonth"), "Day", "Last" if schedule.month_day == "last" else schedule.month_day)
            months = el(by_month, "Months")
            for mo in month_list(schedule.every, start.month):
                el(months, _MONTHS[mo - 1])

    principal = el(el(task, "Principals"), "Principal", None)
    principal.set("id", "Author")
    el(principal, "LogonType", "InteractiveToken")  # runs as the current user, no password stored
    el(principal, "RunLevel", "LeastPrivilege")

    settings = el(task, "Settings")
    el(settings, "MultipleInstancesPolicy", "IgnoreNew")
    el(settings, "DisallowStartIfOnBatteries", "false")
    el(settings, "StopIfGoingOnBatteries", "false")
    el(settings, "AllowHardTerminate", "true")
    el(settings, "StartWhenAvailable", "true")
    el(settings, "RunOnlyIfNetworkAvailable", "true")
    idle = el(settings, "IdleSettings")
    el(idle, "StopOnIdleEnd", "false")
    el(idle, "RestartOnIdle", "false")
    el(settings, "AllowStartOnDemand", "true")
    el(settings, "Enabled", "true" if enabled else "false")
    el(settings, "Hidden", "false")
    el(settings, "RunOnlyIfIdle", "false")
    el(settings, "WakeToRun", "false")
    el(settings, "ExecutionTimeLimit", "PT1H")
    el(settings, "Priority", "7")

    actions = el(task, "Actions")
    actions.set("Context", "Author")
    exe = el(actions, "Exec")
    el(exe, "Command", command)
    el(exe, "Arguments", arguments)
    el(exe, "WorkingDirectory", workdir)

    return '<?xml version="1.0" encoding="UTF-16"?>\n' + ET.tostring(task, encoding="unicode")


# ----- system integration (Windows only) -----------------------------------

def _schtasks(*args: str) -> subprocess.CompletedProcess:
    if not is_supported():
        raise ScheduleError("Automatic scheduling is only available on Windows. Use cron or launchd to run --auto.")
    try:
        return subprocess.run(
            ["schtasks", *args],
            capture_output=True,
            text=True,
            errors="replace",
            creationflags=_NO_WINDOW,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ScheduleError(f"Could not run Windows Task Scheduler: {exc}") from exc


def _fail(proc: subprocess.CompletedProcess, what: str) -> ScheduleError:
    detail = (proc.stderr or proc.stdout or "").strip()
    return ScheduleError(f"Could not {what}: {detail or f'schtasks exit code {proc.returncode}'}")


def install(schedule: Schedule, task_name: str = TASK_NAME, enabled: bool = True) -> Schedule:
    """Create or replace the scheduled task, and remember the choice in config.
    Returns the schedule as registered (weekday pinned for weekly schedules)."""
    schedule = schedule.resolved()
    if schedule.start is not None:  # remember the actual first run date
        schedule = replace(schedule, start=next_start(schedule).date().isoformat())
    command, arguments, workdir = launch_command()
    xml = build_task_xml(schedule, command, arguments, workdir, enabled=enabled)
    fd, path = tempfile.mkstemp(suffix=".xml")
    os.close(fd)
    try:
        Path(path).write_text(xml, encoding="utf-16")
        proc = _schtasks("/Create", "/TN", task_name, "/XML", path, "/F")
    finally:
        os.unlink(path)
    if proc.returncode != 0:
        raise _fail(proc, "create the scheduled task")
    if task_name == TASK_NAME:
        cfg = config.load_config()
        cfg["schedule"] = schedule.to_dict()
        config.save_config(cfg)
    return schedule


def remove(task_name: str = TASK_NAME) -> bool:
    """Delete the task. Returns False if it didn't exist."""
    if not status(task_name).exists:
        return False
    proc = _schtasks("/Delete", "/TN", task_name, "/F")
    if proc.returncode != 0:
        raise _fail(proc, "remove the scheduled task")
    return True


def run_now(task_name: str = TASK_NAME) -> None:
    proc = _schtasks("/Run", "/TN", task_name)
    if proc.returncode != 0:
        raise _fail(proc, "start the scheduled task")


def status(task_name: str = TASK_NAME) -> TaskStatus:
    proc = _schtasks("/Query", "/TN", task_name, "/V", "/FO", "CSV")
    if proc.returncode != 0:
        return TaskStatus(exists=False)
    return parse_query_csv(proc.stdout)


def parse_query_csv(text: str) -> TaskStatus:
    """Parse `schtasks /Query /V /FO CSV`. Columns are positional (headers are localised):
    0 HostName, 1 TaskName, 2 Next Run Time, 3 Status, 4 Logon Mode, 5 Last Run Time, 6 Last Result."""
    rows = [r for r in csv.reader(io.StringIO(text)) if r]
    if len(rows) < 2 or len(rows[1]) < 7:
        return TaskStatus(exists=bool(rows))
    r = rows[1]
    return TaskStatus(True, status=r[3], next_run=r[2], last_run=r[5], last_result=describe_result(r[6]))


def describe_result(code: str) -> str:
    try:
        value = int(code)
    except ValueError:
        return code
    return {
        0: "OK",
        1: "error (see auto.log)",
        2: "not set up: open the app and Connect",
        267011: "has not run yet",   # 0x41303 SCHED_S_TASK_HAS_NOT_RUN
        267009: "running",           # 0x41301 SCHED_S_TASK_RUNNING
    }.get(value, f"code {value}")


def saved_schedule() -> Schedule:
    return Schedule.from_dict(config.load_config().get("schedule"))
