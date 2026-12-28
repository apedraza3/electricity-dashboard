"""Bill-estimate energy projection. Run: python -m unittest discover -s tests"""
import unittest
from datetime import datetime, timedelta

from datetime import date
from zoneinfo import ZoneInfo

from services.calculator import billing_period, complete_hours_peak_kw, project_net_kwh

START = datetime(2026, 12, 1, 7)          # Dec 1 00:00 Denver, in UTC
HOURS = 744.0


def hours(n, kw=10.0, skip=()):
    return [(START + timedelta(hours=i), kw * 1000) for i in range(n) if i not in skip]


class ProjectNetKwh(unittest.TestCase):
    def test_without_totals_it_scales_the_hours_read(self):
        out = project_net_kwh(hours(100), START, HOURS)
        self.assertAlmostEqual(out["projected_kwh"], 7440.0)
        self.assertIsNone(out["meter_kwh"])
        self.assertIn("hourly readings", out["basis"])

    def test_nothing_to_go_on(self):
        self.assertIsNone(project_net_kwh([], START, HOURS)["projected_kwh"])

    def test_totals_from_the_period_start_are_exact_across_a_gap(self):
        # 200 h elapsed; the reader was blind for 100 of them, when the house really drew 20 kW.
        # The hours read say 10 kW; the meter's own total says 100 x 10 + 100 x 20 = 3,000 kWh.
        read = hours(200, skip=range(50, 150))
        first, last = (START, 50000.0), (START + timedelta(hours=200), 53000.0)
        out = project_net_kwh(read, START, HOURS, first, last)
        self.assertAlmostEqual(out["known_kwh"], 3000.0)
        self.assertAlmostEqual(out["projected_kwh"], 3000.0 / 200 * HOURS)
        self.assertAlmostEqual(project_net_kwh(read, START, HOURS)["projected_kwh"], 7440.0)  # the old way: low

    def test_totals_that_start_mid_period_use_the_hourly_average_before_them(self):
        # Totals begin at hour 600 (as in December 2026); before that, 400 of 600 hours were read at 10 kW
        read = hours(600, skip=range(100, 300)) + hours(700)[600:]
        first = (START + timedelta(hours=600), 1000.0)
        last = (START + timedelta(hours=700), 1000.0 + 100 * 12.0)      # 12 kW since the totals began
        out = project_net_kwh(read, START, HOURS, first, last)
        self.assertAlmostEqual(out["known_kwh"], 600 * 10.0 + 1200.0)
        self.assertAlmostEqual(out["known_hours"], 700.0)
        self.assertAlmostEqual(out["projected_kwh"], 7200.0 / 700 * HOURS)
        self.assertIn("hourly average (400 h read)", out["basis"])

    def test_too_short_a_span_or_a_meter_reset_falls_back_to_the_hours(self):
        read = hours(100)
        short = project_net_kwh(read, START, HOURS, (START, 5.0), (START + timedelta(minutes=30), 10.0))
        self.assertIsNone(short["meter_kwh"])
        reset = project_net_kwh(read, START, HOURS, (START, 190000.0), (START + timedelta(hours=100), 12.0))
        self.assertIsNone(reset["meter_kwh"])
        self.assertAlmostEqual(reset["projected_kwh"], 7440.0)

    def test_net_export_is_allowed(self):
        out = project_net_kwh([], START, HOURS, (START, 100.0), (START + timedelta(hours=10), 80.0))
        self.assertAlmostEqual(out["projected_kwh"], -20.0 / 10 * HOURS)


DENVER = ZoneInfo("America/Denver")


def local(y, m, d, h=12):
    return datetime(y, m, d, h, tzinfo=DENVER)


class BillingPeriod(unittest.TestCase):
    READS = [date(2026, 11, 2), date(2026, 12, 1), date(2027, 1, 4)]

    def test_period_runs_between_meter_reads_not_calendar_months(self):
        start, end = billing_period(local(2027, 1, 2), self.READS)
        self.assertEqual((start, end), (local(2026, 12, 1, 0), local(2027, 1, 4, 0)))

    def test_new_period_starts_on_the_read_date(self):
        start, end = billing_period(local(2027, 1, 4, 1), self.READS)
        self.assertEqual((start, end), (local(2027, 1, 4, 0), local(2027, 2, 4, 0)))

    def test_read_dates_that_ran_out_keep_stepping_a_month(self):
        start, end = billing_period(local(2027, 3, 20), self.READS)
        self.assertEqual((start, end), (local(2027, 3, 4, 0), local(2027, 4, 4, 0)))

    def test_without_read_dates_it_is_the_calendar_month(self):
        start, end = billing_period(local(2026, 12, 27), [])
        self.assertEqual((start, end), (local(2026, 12, 1, 0), local(2027, 1, 1, 0)))


class Peak(unittest.TestCase):
    def test_hour_in_progress_cannot_set_the_peak(self):
        now_hour = START + timedelta(hours=3)
        rows = [(START, 12000.0), (START + timedelta(hours=1), 14608.0),
                (START + timedelta(hours=2), None), (now_hour, 17000.0)]
        self.assertAlmostEqual(complete_hours_peak_kw(rows, now_hour), 14.608)

    def test_no_finished_hour_gives_none(self):
        self.assertIsNone(complete_hours_peak_kw([(START, 17000.0)], START))


if __name__ == "__main__":
    unittest.main()
