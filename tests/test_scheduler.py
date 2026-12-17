import os
import sys
import xml.etree.ElementTree as ET
from datetime import datetime

import pytest

import scheduler as sch
from scheduler import Schedule, ScheduleError

NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
NOW = datetime(2026, 10, 13, 14, 30)  # a Tuesday afternoon


def xml_for(schedule, now=NOW, enabled=True):
    text = sch.build_task_xml(schedule, r"C:\Apps\SMP.exe", "--auto", r"C:\Apps", now=now, enabled=enabled)
    assert text.startswith('<?xml version="1.0" encoding="UTF-16"?>')
    return ET.fromstring(text.split("\n", 1)[1])


def find(root, path):
    return root.find(path, NS)


# ----- validation ----------------------------------------------------------------

@pytest.mark.parametrize(
    "s",
    [Schedule(0, "days"), Schedule(24, "hours"), Schedule(5, "months"), Schedule(1, "fortnights"),
     Schedule(1, "days", "25:00"), Schedule(1, "days", "9am"), Schedule(1, "days", ""),
     Schedule(1, "weeks", "09:00", weekday=7),
     Schedule(1, "months", "09:00", month_day="29"), Schedule(1, "months", "09:00", month_day="0"),
     Schedule(1, "months", "09:00", month_day="first")],
)
def test_invalid_schedules_rejected(s):
    with pytest.raises(ScheduleError):
        s.validate()


@pytest.mark.parametrize("s", [Schedule(1, "hours"), Schedule(23, "hours"), Schedule(3, "days", "00:00"),
                               Schedule(2, "weeks", "23:59"), Schedule(6, "months")])
def test_valid_schedules_accepted(s):
    s.validate()


def test_from_dict_tolerates_junk():
    assert Schedule.from_dict(None) == Schedule()
    assert Schedule.from_dict({"every": "x"}) == Schedule()
    assert Schedule.from_dict({"every": "3", "unit": "hours", "at": "08:15"}) == Schedule(3, "hours", "08:15")
    # schedules saved by older versions (no month_day) keep running on the 1st
    assert Schedule.from_dict({"every": 1, "unit": "months", "at": "09:00"}).month_day == "1"
    last = Schedule(1, "months", "23:30", month_day="last")
    assert Schedule.from_dict(last.to_dict()) == last


# ----- timing --------------------------------------------------------------------

def test_next_start_today_if_ahead_else_tomorrow():
    assert sch.next_start(Schedule(at="15:00"), NOW) == datetime(2026, 10, 13, 15, 0)
    assert sch.next_start(Schedule(at="09:00"), NOW) == datetime(2026, 10, 14, 9, 0)
    assert sch.next_start(Schedule(at="14:30"), NOW) == datetime(2026, 10, 14, 14, 30)  # not "now"


def test_month_list_spreads_evenly_from_first_month():
    assert sch.month_list(1, 11) == list(range(1, 13))
    assert sch.month_list(3, 11) == [2, 5, 8, 11]       # Nov, Feb, May, Aug
    assert sch.month_list(12, 11) == [11]
    assert sch.month_list(6, 1) == [1, 7]


def test_next_start_monthly_lands_on_the_chosen_day():
    first = Schedule(1, "months", "09:00")
    assert sch.next_start(first, NOW) == datetime(2026, 11, 1, 9, 0)              # 1 Oct passed
    assert sch.next_start(first, datetime(2026, 12, 5)) == datetime(2027, 1, 1, 9, 0)  # wraps the year
    assert sch.next_start(first, datetime(2026, 10, 1, 8, 0)) == datetime(2026, 10, 1, 9, 0)  # later today
    last = Schedule(1, "months", "23:30", month_day="last")
    assert sch.next_start(last, NOW) == datetime(2026, 10, 31, 23, 30)
    assert sch.next_start(last, datetime(2026, 10, 31, 23, 45)) == datetime(2026, 11, 30, 23, 30)
    assert sch.next_start(last, datetime(2027, 2, 1)) == datetime(2027, 2, 28, 23, 30)
    assert sch.next_start(Schedule(1, "months", "09:00", month_day="13"), NOW) == datetime(2026, 11, 13, 9, 0)
    assert sch.next_start(Schedule(1, "months", "15:00", month_day="13"), NOW) == datetime(2026, 10, 13, 15, 0)


def test_start_date_sets_the_first_run():
    # every 35 days from 1 Nov: first run 1 Nov, whatever today is
    assert sch.next_start(Schedule(35, "days", "09:00", start="2026-11-01"), NOW) == datetime(2026, 11, 1, 9, 0)
    assert sch.next_start(Schedule(6, "hours", "08:00", start="2026-10-20"), NOW) == datetime(2026, 10, 20, 8, 0)
    # a start date in the past means "from now"
    assert sch.next_start(Schedule(1, "days", "15:00", start="2026-01-01"), NOW) == datetime(2026, 10, 13, 15, 0)
    assert sch.next_start(Schedule(1, "days", "09:00", start="2026-10-13"), NOW) == datetime(2026, 10, 14, 9, 0)
    # monthly: the first chosen day on or after the start date
    assert sch.next_start(Schedule(1, "months", "09:00", start="2026-11-02"), NOW) == datetime(2026, 12, 1, 9, 0)
    assert sch.next_start(Schedule(1, "months", "09:00", month_day="last", start="2026-11-02"),
                          NOW) == datetime(2026, 11, 30, 9, 0)


def test_weekly_start_date_picks_the_weekday():
    monday = Schedule(1, "weeks", "09:00", start="2026-10-19").resolved(NOW)  # 19 Oct 2026 is a Monday
    assert monday.weekday == 0
    assert monday.describe(NOW) == "every Monday at 09:00"
    # a new start date overrides a weekday pinned earlier
    assert Schedule(1, "weeks", "09:00", weekday=1, start="2026-10-23").resolved(NOW).weekday == 4


def test_start_date_validation_and_round_trip():
    with pytest.raises(ScheduleError):
        Schedule(1, "days", "09:00", start="31/12/2026").validate()
    s = Schedule(35, "days", "09:00", start="2026-11-01")
    assert Schedule.from_dict(s.to_dict()) == s
    assert Schedule.from_dict({"every": 1, "unit": "days", "start": "garbage"}).start is None
    assert Schedule.from_dict({"every": 1, "unit": "days"}).start is None


def test_xml_start_boundary_follows_start_date():
    root = xml_for(Schedule(35, "days", "09:00", start="2026-11-01"))
    trig = find(root, "t:Triggers/t:CalendarTrigger")
    assert find(trig, "t:StartBoundary").text == "2026-11-01T09:00:00"
    assert find(trig, "t:ScheduleByDay/t:DaysInterval").text == "35"
    root = xml_for(Schedule(1, "months", "23:30", month_day="last"))
    assert find(root, "t:Triggers/t:CalendarTrigger/t:StartBoundary").text == "2026-10-31T23:30:00"


def test_run_day_handles_month_lengths_and_leap_years():
    assert sch.run_day(2026, 2, "last") == 28
    assert sch.run_day(2028, 2, "last") == 29
    assert sch.run_day(2026, 4, "last") == 30
    assert sch.run_day(2026, 12, "last") == 31
    assert sch.run_day(2026, 2, "15") == 15


@pytest.mark.parametrize("n,label", [(1, "1st"), (2, "2nd"), (3, "3rd"), (4, "4th"), (11, "11th"),
                                     (12, "12th"), (13, "13th"), (21, "21st"), (22, "22nd"), (28, "28th")])
def test_ordinal(n, label):
    assert sch.ordinal(n) == label


def test_describe():
    assert Schedule(1, "hours", "09:00").describe(NOW) == "every hour (from 09:00)"
    assert Schedule(6, "hours", "09:00").describe(NOW) == "every 6 hours (from 09:00)"
    assert Schedule(1, "days", "09:00").describe(NOW) == "every day at 09:00"
    assert Schedule(1, "weeks", "18:00").describe(NOW) == "every Tuesday at 18:00"
    assert Schedule(2, "weeks", "09:00").describe(NOW) == "every 2 weeks on Wednesday at 09:00"
    assert Schedule(1, "months", "09:00").describe(NOW) == "on the 1st of every month at 09:00"
    assert Schedule(1, "months", "23:30", month_day="last").describe(NOW) == "on the last day of every month at 23:30"
    assert Schedule(3, "months", "09:00", month_day="15").describe(NOW) == "on the 15th of every 3 months at 09:00"


# ----- XML -------------------------------------------------------------------------

def test_hourly_xml_uses_repeating_time_trigger():
    root = xml_for(Schedule(6, "hours", "15:00"))
    trig = find(root, "t:Triggers/t:TimeTrigger")
    assert find(trig, "t:Repetition/t:Interval").text == "PT6H"
    assert find(trig, "t:StartBoundary").text == "2026-10-13T15:00:00"


def test_daily_xml():
    root = xml_for(Schedule(2, "days", "09:00"))
    trig = find(root, "t:Triggers/t:CalendarTrigger")
    assert find(trig, "t:ScheduleByDay/t:DaysInterval").text == "2"
    assert find(trig, "t:StartBoundary").text == "2026-10-14T09:00:00"


def test_weekly_xml_runs_on_start_weekday():
    root = xml_for(Schedule(1, "weeks", "18:00"))
    week = find(root, "t:Triggers/t:CalendarTrigger/t:ScheduleByWeek")
    assert find(week, "t:WeeksInterval").text == "1"
    assert find(week, "t:DaysOfWeek/t:Tuesday") is not None


def test_weekly_pinned_weekday_is_kept_on_later_days():
    pinned = Schedule(1, "weeks", "18:00").resolved(NOW)  # saved on a Tuesday
    assert pinned.weekday == 1
    later = datetime(2026, 10, 16, 10, 0)  # viewed on a Friday
    assert pinned.describe(later) == "every Tuesday at 18:00"
    assert Schedule.from_dict(pinned.to_dict()) == pinned
    root = xml_for(Schedule(1, "weeks", "18:00", weekday=4))
    assert find(root, "t:Triggers/t:CalendarTrigger/t:ScheduleByWeek/t:DaysOfWeek/t:Friday") is not None


def test_monthly_xml_runs_on_the_1st_of_selected_months():
    root = xml_for(Schedule(3, "months", "09:00"))
    month = find(root, "t:Triggers/t:CalendarTrigger/t:ScheduleByMonth")
    assert find(month, "t:DaysOfMonth/t:Day").text == "1"
    assert [m.tag.split("}")[1] for m in find(month, "t:Months")] == ["February", "May", "August", "November"]


def test_monthly_last_day_xml_uses_task_schedulers_last_value():
    root = xml_for(Schedule(1, "months", "23:30", month_day="last"))
    month = find(root, "t:Triggers/t:CalendarTrigger/t:ScheduleByMonth")
    assert find(month, "t:DaysOfMonth/t:Day").text == "Last"
    assert len(find(month, "t:Months")) == 12
    # every 3 months: 31 Oct is still ahead, so the cycle starts with October
    root = xml_for(Schedule(3, "months", "23:30", month_day="last"))
    months = find(root, "t:Triggers/t:CalendarTrigger/t:ScheduleByMonth/t:Months")
    assert [m.tag.split("}")[1] for m in months] == ["January", "April", "July", "October"]


def test_monthly_specific_day_xml():
    root = xml_for(Schedule(1, "months", "09:00", month_day="15"))
    assert find(root, "t:Triggers/t:CalendarTrigger/t:ScheduleByMonth/t:DaysOfMonth/t:Day").text == "15"


def test_xml_settings_action_and_principal():
    root = xml_for(Schedule())
    s = find(root, "t:Settings")
    assert find(s, "t:StartWhenAvailable").text == "true"
    assert find(s, "t:MultipleInstancesPolicy").text == "IgnoreNew"
    assert find(s, "t:DisallowStartIfOnBatteries").text == "false"
    assert find(s, "t:Enabled").text == "true"
    assert find(root, "t:Principals/t:Principal/t:LogonType").text == "InteractiveToken"
    assert find(root, "t:Actions/t:Exec/t:Command").text == r"C:\Apps\SMP.exe"
    assert find(root, "t:Actions/t:Exec/t:Arguments").text == "--auto"
    assert find(xml_for(Schedule(), enabled=False), "t:Settings/t:Enabled").text == "false"


def test_xml_escapes_special_characters_in_paths():
    text = sch.build_task_xml(Schedule(), r"C:\R&D <apps>\SMP.exe", "--auto", r"C:\R&D <apps>", now=NOW)
    root = ET.fromstring(text.split("\n", 1)[1])
    assert find(root, "t:Actions/t:Exec/t:Command").text == r"C:\R&D <apps>\SMP.exe"


def test_launch_command_from_source_runs_main_py_with_auto():
    prog, args, workdir = sch.launch_command()
    assert args.endswith('main.py" --auto')
    assert os.path.isfile(args.split('"')[1])
    assert os.path.isdir(workdir)


def test_launch_command_frozen(monkeypatch, tmp_path):
    exe = tmp_path / "SpotifyMonthlyPlaylists.exe"
    exe.write_bytes(b"")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    assert sch.launch_command() == (str(exe.resolve()), "--auto", str(tmp_path.resolve()))


# ----- schtasks output parsing ------------------------------------------------------

def test_parse_query_csv_is_positional():
    text = (
        '"HostName","TaskName","Next Run Time","Status","Logon Mode","Last Run Time","Last Result","Author"\n'
        '"PC","\\SpotifyMonthlyPlaylists\\Auto Sync","14/10/2026 9:00:00 AM","Ready","Interactive only",'
        '"30/11/1999 12:00:00 AM","267011","me"\n'
    )
    st = sch.parse_query_csv(text)
    assert st.exists and st.status == "Ready"
    assert st.next_run == "14/10/2026 9:00:00 AM"
    assert st.last_result == "has not run yet"


def test_describe_result_codes():
    assert sch.describe_result("0") == "OK"
    assert sch.describe_result("2").startswith("not set up")
    assert sch.describe_result("-2147024894") == "code -2147024894"


# ----- real Task Scheduler (opt-in) -------------------------------------------------

@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("SMP_TEST_SCHTASKS") != "1",
    reason="set SMP_TEST_SCHTASKS=1 on Windows to test against the real Task Scheduler",
)
@pytest.mark.parametrize("s", [Schedule(6, "hours"), Schedule(2, "days"), Schedule(1, "weeks"), Schedule(3, "months"),
                               Schedule(1, "months", "23:30", month_day="last"),
                               Schedule(3, "months", "23:30", month_day="last"),
                               Schedule(1, "months", "09:00", month_day="15"),
                               Schedule(35, "days", "09:00", start="2099-01-01"),
                               Schedule(1, "weeks", "09:00", start="2099-01-05")])
def test_real_task_scheduler_round_trip(s):
    name = r"SpotifyMonthlyPlaylists\pytest-disabled"
    try:
        sch.install(s, task_name=name, enabled=False)  # disabled: can never actually fire
        st = sch.status(name)
        assert st.exists
        assert st.status.lower() == "disabled"
    finally:
        sch.remove(name)
    assert not sch.status(name).exists
