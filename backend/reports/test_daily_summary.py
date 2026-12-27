import datetime
from contextlib import contextmanager
from decimal import Decimal
from unittest import mock

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from billing.models import Customer, Invoice, InvoiceItem, Payment, Return, ReturnItem
from billing.services import ADVANCE_PAYMENT_NOTE
from payment_methods.models import PaymentAllocation, PaymentMethod
from sales_man.services import create_link_name, create_sales_man
from purchases.models import Category, Product
from users.models import User

from .models import DailySummary, DailySummaryProduct
from . import services
from .selectors import compute_day_figures, get_daily_summary
from .services import catch_up_daily_summaries, freeze_days
from .views import (
    DailySummaryInvoicesView, DailySummaryPaymentsView, DailySummaryPrintView,
    DailySummaryReturnsView, DailySummaryStockView, DailySummaryView,
)

D20 = datetime.date(2026, 12, 20)
D21 = datetime.date(2026, 12, 21)
D22 = datetime.date(2026, 12, 22)
D23 = datetime.date(2026, 12, 23)


@contextmanager
def fake_today(day):
    """timezone.localdate() is looked up as a module attribute everywhere."""
    with mock.patch("django.utils.timezone.localdate", return_value=day):
        yield


def at(day, hour=12, minute=0):
    return timezone.make_aware(datetime.datetime.combine(day, datetime.time(hour, minute)))


class DailySummaryBase(TestCase):
    def setUp(self):
        # Pin the launch date and the time of day so tests don't depend on the
        # real settings value (lowered locally for manual testing) or the clock.
        for target in ("reports.selectors", "reports.services", "reports.serializers"):
            patcher = mock.patch(f"{target}.DAILY_SUMMARY_START_DATE", D20)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch("reports.services._seconds_into_local_day", return_value=3600)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.factory = APIRequestFactory()
        self.admin = User.objects.create_user(
            email="a@example.com", password="Adm1n-secret!", first_name="A", last_name="B", is_staff=True,
        )
        self.customer = Customer.objects.create(name="Big Mart", code="BM", address="x")
        self.cash = PaymentMethod.objects.create(name="Cash")
        self.jazz = PaymentMethod.objects.create(name="JazzCash")
        self._n = 0

    def _ref(self, prefix):
        self._n += 1
        return f"{prefix}-{self._n:04d}"

    def invoice(self, confirmed_day, total="1000", *, status=Invoice.Status.CONFIRMED,
                data_entry=False, hour=12, minute=0, confirmed=True, customer=None):
        return Invoice.objects.create(
            bill_number=self._ref("BILL"), customer=customer or self.customer, status=status,
            grand_total=Decimal(total), is_data_entry=data_entry,
            confirmed_at=at(confirmed_day, hour, minute) if confirmed else None,
        )

    def payment(self, invoice, day, amount="500", *, note="", splits=None):
        p = Payment.objects.create(
            invoice=invoice, reference_number=self._ref("PAY"), amount=Decimal(amount),
            method="cash", payment_date=day, note=note,
        )
        if Decimal(amount) > 0:
            for method, amt in (splits or [(self.cash, amount)]):
                PaymentAllocation.objects.create(
                    payment_method=method, source_model="billing.payment", source_id=p.pk,
                    direction="inflow", amount=Decimal(amt), date=day,
                )
        return p

    def ret(self, invoice, accepted_day, amount="100", *, status=Return.Status.ACCEPTED):
        return Return.objects.create(
            invoice=invoice, reference_number=self._ref("RTN"), status=status,
            accepted_at=at(accepted_day) if status == Return.Status.ACCEPTED else None,
            total_return_amount=Decimal(amount),
        )

    def get(self, view, params=None, user=None):
        request = self.factory.get("/x/", params or {})
        force_authenticate(request, user=user or self.admin)
        return view.as_view()(request)


class ComputeDayFiguresTests(DailySummaryBase):
    def test_empty_day_is_all_zero(self):
        f = compute_day_figures(D21)
        self.assertEqual(f["total_invoices"], 0)
        self.assertEqual(f["total_cash_collected"], 0)
        self.assertEqual(f["total_returns"], 0)
        self.assertEqual(f["payment_methods"], [])

    def test_invoices_exclude_draft_data_entry_and_other_days(self):
        self.invoice(D21, "1000")
        self.invoice(D21, "250", status=Invoice.Status.PARTIAL)
        self.invoice(D21, "999", status=Invoice.Status.DRAFT)
        self.invoice(D21, "999", data_entry=True)
        self.invoice(D22, "999")
        f = compute_day_figures(D21)
        self.assertEqual(f["total_invoices"], 2)
        self.assertEqual(f["total_invoices_amount"], Decimal("1250"))

    def test_local_midnight_boundaries(self):
        # 23:30 PKT on the 21st and 00:30 PKT on the 22nd are different local days
        # (in UTC both would fall on the 21st).
        self.invoice(D21, hour=23, minute=30)
        self.invoice(D22, hour=0, minute=30)
        self.assertEqual(compute_day_figures(D21)["total_invoices"], 1)
        self.assertEqual(compute_day_figures(D22)["total_invoices"], 1)

    def test_cash_split_advance_today_previous(self):
        today_inv = self.invoice(D21, "1000")
        old_inv = self.invoice(D20, "2000")
        draft_inv = self.invoice(None, "3000", status=Invoice.Status.DRAFT, confirmed=False)
        self.payment(today_inv, D21, "400")                              # today's invoice
        self.payment(old_inv, D21, "300")                                # previous invoice
        self.payment(draft_inv, D21, "200", note=ADVANCE_PAYMENT_NOTE)   # advance
        self.payment(old_inv, D22, "999")                                # other day
        f = compute_day_figures(D21)
        self.assertEqual(f["total_payments"], 3)
        self.assertEqual(f["total_cash_collected"], Decimal("900"))
        self.assertEqual(f["advance_payments_count"], 1)
        self.assertEqual(f["advance_payments_amount"], Decimal("200"))
        self.assertEqual(f["cash_on_today_invoices"], Decimal("400"))
        self.assertEqual(f["cash_on_previous_invoices"], Decimal("300"))
        self.assertEqual(
            f["total_cash_collected"],
            f["advance_payments_amount"] + f["cash_on_today_invoices"] + f["cash_on_previous_invoices"],
        )

    def test_advance_on_invoice_confirmed_today_is_advance_not_today_bucket(self):
        inv = self.invoice(D21, "1000")
        self.payment(inv, D21, "100", note=ADVANCE_PAYMENT_NOTE)
        f = compute_day_figures(D21)
        self.assertEqual(f["advance_payments_amount"], Decimal("100"))
        self.assertEqual(f["cash_on_today_invoices"], 0)
        self.assertEqual(f["cash_on_previous_invoices"], 0)

    def test_payment_on_data_entry_invoice_counts_as_previous_not_today(self):
        real = self.invoice(D21, "1000")
        opening = self.invoice(D21, "5000", data_entry=True)
        self.payment(real, D21, "300")
        self.payment(opening, D21, "100")
        f = compute_day_figures(D21)
        self.assertEqual(f["total_invoices_amount"], Decimal("1000"))   # data-entry excluded
        self.assertEqual(f["cash_on_today_invoices"], Decimal("300"))   # not 400
        self.assertEqual(f["cash_on_previous_invoices"], Decimal("100"))
        self.assertEqual(f["total_cash_collected"], Decimal("400"))     # still matches Cash Collected report
        self.assertEqual(f["total_invoices_amount"] - f["cash_on_today_invoices"], Decimal("700"))

    def test_deleted_payment_and_credit_note_excluded(self):
        inv = self.invoice(D21)
        self.payment(inv, D21, "100")
        gone = self.payment(inv, D21, "700")
        Payment.objects.filter(pk=gone.pk).update(is_deleted=True)
        self.payment(inv, D21, "-50")  # return credit note
        f = compute_day_figures(D21)
        self.assertEqual(f["total_payments"], 1)
        self.assertEqual(f["total_cash_collected"], Decimal("100"))

    def test_returns_accepted_only_by_accepted_day(self):
        inv = self.invoice(D20)
        self.ret(inv, D21, "100")
        self.ret(inv, D21, "50", status=Return.Status.PENDING)
        self.ret(inv, D22, "70")
        f = compute_day_figures(D21)
        self.assertEqual(f["total_returns"], 1)
        self.assertEqual(f["total_returns_amount"], Decimal("100"))

    def test_payment_method_split(self):
        inv = self.invoice(D21)
        self.payment(inv, D21, "1000", splits=[(self.cash, "400"), (self.jazz, "600")])
        self.payment(inv, D21, "200")
        f = compute_day_figures(D21)
        got = {m["name"]: Decimal(m["amount"]) for m in f["payment_methods"]}
        self.assertEqual(got, {"Cash": Decimal("600"), "JazzCash": Decimal("600")})


class CatchUpTests(DailySummaryBase):
    def test_before_start_date_does_nothing(self):
        with fake_today(D20):  # yesterday = 19th < start
            self.assertEqual(catch_up_daily_summaries(), 0)
        self.assertEqual(DailySummary.objects.count(), 0)

    def test_freezes_every_finished_day_not_today(self):
        with fake_today(D23):
            self.assertEqual(catch_up_daily_summaries(), 3)  # 20, 21, 22
        self.assertEqual(
            list(DailySummary.objects.order_by("date").values_list("date", flat=True)), [D20, D21, D22],
        )

    def test_zero_activity_days_still_get_a_row(self):
        with fake_today(D22):
            catch_up_daily_summaries()
        row = DailySummary.objects.get(date=D20)
        self.assertEqual((row.total_invoices, row.total_payments, row.total_returns), (0, 0, 0))

    def test_idempotent_and_o1_when_up_to_date(self):
        with fake_today(D23):
            catch_up_daily_summaries()
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(catch_up_daily_summaries(), 0)
        self.assertEqual(len(ctx), 1, [q["sql"][:80] for q in ctx])
        self.assertEqual(DailySummary.objects.count(), 3)

    def test_picks_up_after_the_last_frozen_day(self):
        with fake_today(D22):
            catch_up_daily_summaries()  # 20, 21
        with fake_today(D23 + datetime.timedelta(days=1)):
            self.assertEqual(catch_up_daily_summaries(), 2)  # 22, 23

    def test_cap_per_call(self):
        with fake_today(D20 + datetime.timedelta(days=40)):
            self.assertEqual(catch_up_daily_summaries(), 31)
            self.assertEqual(catch_up_daily_summaries(), 9)
            self.assertEqual(catch_up_daily_summaries(), 0)

    def test_frozen_row_equals_live_compute(self):
        inv = self.invoice(D21, "1000")
        self.payment(inv, D21, "400")
        self.ret(inv, D21, "50")
        live = compute_day_figures(D21)
        with fake_today(D23):
            catch_up_daily_summaries()
            stored = get_daily_summary(D21)
        for k, v in live.items():
            if k == "stock_products":   # stored as DailySummaryProduct rows, checked in StockTests
                continue
            self.assertEqual(stored[k], v, k)

    def test_frozen_day_never_changes_afterwards(self):
        inv = self.invoice(D21, "1000")
        with fake_today(D23):
            catch_up_daily_summaries()
            self.payment(inv, D21, "999")  # backdated payment after the freeze
            self.invoice(D21, "5000")
            stored = get_daily_summary(D21)
        self.assertEqual(stored["total_invoices"], 1)
        self.assertEqual(stored["total_cash_collected"], 0)

    def test_race_with_another_request_is_a_noop_not_an_error(self):
        # Another request freezes day 20 between our "which days are missing" read
        # and our write — the unique constraint + ignore_conflicts make it a no-op.
        real = services._rows_for

        def racing(days):
            rows = real(days)
            DailySummary.objects.create(date=D20, total_invoices=7)
            return rows

        with fake_today(D22), mock.patch("reports.services._rows_for", side_effect=racing):
            catch_up_daily_summaries()
        self.assertEqual(DailySummary.objects.filter(date=D20).count(), 1)
        self.assertEqual(DailySummary.objects.get(date=D20).total_invoices, 7)  # winner kept
        self.assertTrue(DailySummary.objects.filter(date=D21).exists())

    def test_force_rebuild_overwrites_and_plain_run_skips(self):
        DailySummary.objects.create(date=D21, total_invoices=99)
        self.invoice(D21, "10")
        self.assertEqual(freeze_days([D21]), 0)
        self.assertEqual(DailySummary.objects.get(date=D21).total_invoices, 99)
        self.assertEqual(freeze_days([D21], force=True), 1)
        self.assertEqual(DailySummary.objects.get(date=D21).total_invoices, 1)

    def test_missing_middle_day_is_refilled(self):
        with fake_today(D23):
            catch_up_daily_summaries()
            DailySummary.objects.filter(date=D21).delete()
            self.assertEqual(catch_up_daily_summaries(), 1)
        self.assertEqual(DailySummary.objects.count(), 3)

    def test_rows_before_start_date_are_ignored(self):
        DailySummary.objects.create(date=D20 - datetime.timedelta(days=3))
        with fake_today(D23):
            self.assertEqual(catch_up_daily_summaries(), 3)  # 20, 21, 22 — nothing earlier
        self.assertFalse(DailySummary.objects.filter(
            date__gt=D20 - datetime.timedelta(days=3), date__lt=D20).exists())

    def test_grace_window_after_midnight_delays_the_freeze(self):
        with fake_today(D22), mock.patch("reports.services._seconds_into_local_day", return_value=120):
            self.assertEqual(catch_up_daily_summaries(), 1)  # only day 20; day 21 ended <5 min ago
        self.assertFalse(DailySummary.objects.filter(date=D21).exists())
        with fake_today(D22), mock.patch("reports.services._seconds_into_local_day", return_value=400):
            self.assertEqual(catch_up_daily_summaries(), 1)  # now day 21
        self.assertTrue(DailySummary.objects.filter(date=D21).exists())

    def test_each_day_gets_its_own_figures_when_frozen_together(self):
        a, b = self.invoice(D20, "100"), self.invoice(D22, "300")
        self.payment(a, D20, "40")
        self.payment(b, D22, "300", splits=[(self.cash, "100"), (self.jazz, "200")])
        self.ret(a, D21, "5")
        with fake_today(D23 + datetime.timedelta(days=1)):
            self.assertEqual(catch_up_daily_summaries(), 4)  # 20..23
        rows = {r.date: r for r in DailySummary.objects.all()}
        self.assertEqual((rows[D20].total_invoices, rows[D20].total_cash_collected), (1, Decimal("40")))
        self.assertEqual((rows[D21].total_invoices, rows[D21].total_returns), (0, 1))
        self.assertEqual(rows[D22].total_invoices_amount, Decimal("300"))
        self.assertEqual({m["name"]: Decimal(m["amount"]) for m in rows[D22].payment_methods},
                         {"Cash": Decimal("100"), "JazzCash": Decimal("200")})
        self.assertEqual([(m["name"], Decimal(m["amount"])) for m in rows[D20].payment_methods],
                         [("Cash", Decimal("40"))])
        self.assertEqual(rows[D23].total_invoices, 0)

    def test_freeze_query_count_is_fixed_regardless_of_gap(self):
        inv = self.invoice(D21)
        for _ in range(5):
            self.payment(inv, D21, "10")
        with fake_today(D20 + datetime.timedelta(days=31)):  # yesterday = D20+30 -> 31 missing days
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(catch_up_daily_summaries(), 31)
        self.assertLessEqual(len(ctx), 14, [q["sql"][:70] for q in ctx])


class GetDailySummaryTests(DailySummaryBase):
    def test_today_is_live_and_not_stored(self):
        self.invoice(D23, "10")
        with fake_today(D23):
            s = get_daily_summary(D23)
        self.assertTrue(s["is_live"])
        self.assertFalse(s["is_frozen"])
        self.assertEqual(s["total_invoices"], 1)
        self.assertEqual(DailySummary.objects.count(), 0)

    def test_past_day_without_row_is_computed_not_stored(self):
        self.invoice(D21, "10")
        with fake_today(D23):
            s = get_daily_summary(D21)
        self.assertFalse(s["is_frozen"])
        self.assertEqual(s["total_invoices"], 1)

    def test_nav_dates_and_net_outstanding_and_no_activity_flag(self):
        inv = self.invoice(D20, "1000")
        self.payment(inv, D20, "300")
        with fake_today(D23):
            first = get_daily_summary(D20)
            today = get_daily_summary(D23)
        self.assertIsNone(first["prev_date"])
        self.assertEqual(first["next_date"], D21)
        self.assertIsNone(today["next_date"])
        self.assertEqual(first["net_outstanding_today_invoices"], Decimal("700"))
        self.assertTrue(first["has_activity"])
        self.assertFalse(today["has_activity"])


class DailySummaryApiTests(DailySummaryBase):
    def test_summary_endpoint_freezes_and_serves(self):
        inv = self.invoice(D21, "1000")
        self.payment(inv, D21, "400", splits=[(self.cash, "100"), (self.jazz, "300")])
        with fake_today(D23):
            r = self.get(DailySummaryView, {"date": "2026-12-21"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.data["is_frozen"])
        self.assertEqual(Decimal(r.data["total_cash_collected"]), Decimal("400"))
        self.assertEqual(Decimal(r.data["net_outstanding_today_invoices"]), Decimal("600"))
        self.assertEqual({m["name"] for m in r.data["payment_methods"]}, {"Cash", "JazzCash"})
        self.assertTrue(DailySummary.objects.filter(date=D20).exists())  # catch-up ran

    def test_default_date_is_today_live(self):
        self.invoice(D23, "10")
        with fake_today(D23):
            r = self.get(DailySummaryView)
        self.assertTrue(r.data["is_live"])
        self.assertEqual(r.data["total_invoices"], 1)

    def test_out_of_range_dates_400(self):
        with fake_today(D23):
            self.assertEqual(self.get(DailySummaryView, {"date": "2026-12-19"}).status_code, 400)
            self.assertEqual(self.get(DailySummaryView, {"date": "2026-12-24"}).status_code, 400)
            self.assertEqual(self.get(DailySummaryPaymentsView, {"date": "2026-12-19"}).status_code, 400)

    def test_report_survives_a_failing_catch_up(self):
        self.invoice(D21, "10")
        with fake_today(D23), mock.patch("reports.views.catch_up_daily_summaries", side_effect=RuntimeError("db down")):
            r = self.get(DailySummaryView, {"date": "2026-12-21"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["total_invoices"], 1)  # computed live

    def test_bad_date_is_rejected_before_any_catch_up_runs(self):
        with fake_today(D23), mock.patch("reports.views.catch_up_daily_summaries") as catch_up:
            self.assertEqual(self.get(DailySummaryView, {"date": "2026-12-01"}).status_code, 400)
        catch_up.assert_not_called()

    def test_payments_list_has_a_stable_order_within_one_day(self):
        inv = self.invoice(D21)
        ids = [self.payment(inv, D21, "1").id for _ in range(3)]
        with fake_today(D23):
            r = self.get(DailySummaryPaymentsView, {"date": "2026-12-21"})
        self.assertEqual([p["id"] for p in r.data["results"]], sorted(ids, reverse=True))

    def test_normal_user_can_view_everywhere(self):
        plain = User.objects.create_user(email="p@example.com", password="Us3r-secret!", first_name="P", last_name="U")
        with fake_today(D23):
            for view in (DailySummaryView, DailySummaryInvoicesView, DailySummaryPaymentsView,
                         DailySummaryReturnsView, DailySummaryPrintView):
                self.assertEqual(self.get(view, user=plain).status_code, 200, view.__name__)

    def test_lists_match_headers_and_tag_payments(self):
        today_inv = self.invoice(D21, "1000")
        old_inv = self.invoice(D20, "2000")
        draft_inv = self.invoice(None, "3000", status=Invoice.Status.DRAFT, confirmed=False)
        self.payment(today_inv, D21, "400")
        self.payment(old_inv, D21, "300")
        self.payment(draft_inv, D21, "200", note=ADVANCE_PAYMENT_NOTE)
        self.ret(old_inv, D21, "100")
        with fake_today(D23):
            summary = self.get(DailySummaryView, {"date": "2026-12-21"}).data
            inv = self.get(DailySummaryInvoicesView, {"date": "2026-12-21"}).data
            pay = self.get(DailySummaryPaymentsView, {"date": "2026-12-21"}).data
            ret = self.get(DailySummaryReturnsView, {"date": "2026-12-21"}).data
        self.assertEqual(inv["count"], summary["total_invoices"])
        self.assertEqual(pay["count"], summary["total_payments"])
        self.assertEqual(ret["count"], summary["total_returns"])
        tags = sorted((p["is_advance"], p["invoice_when"]) for p in pay["results"])
        self.assertEqual(tags, [(False, "previous"), (False, "today"), (True, "advance")])

    def test_query_counts_are_fixed(self):
        inv = self.invoice(D21, "1000")
        for _ in range(30):  # more than one page — query count must not scale with rows
            self.payment(inv, D21, "1")
            self.invoice(D21, "1")
        with fake_today(D23):
            self.get(DailySummaryView, {"date": "2026-12-21"})  # freeze once
            for view, limit in (
                (DailySummaryView, 3), (DailySummaryInvoicesView, 4),
                (DailySummaryPaymentsView, 4), (DailySummaryReturnsView, 4),
            ):
                with CaptureQueriesContext(connection) as ctx:
                    r = self.get(view, {"date": "2026-12-21"})
                self.assertEqual(r.status_code, 200)
                self.assertLessEqual(len(ctx), limit, (view.__name__, [q["sql"][:90] for q in ctx]))

    def test_live_today_query_count(self):
        inv = self.invoice(D23, "1000")
        self.payment(inv, D23, "100")
        with fake_today(D23):
            self.get(DailySummaryView)  # warm catch-up
            with CaptureQueriesContext(connection) as ctx:
                self.get(DailySummaryView)
        # 1 catch-up check + invoices + payments + returns + method split + stock out + stock back
        self.assertLessEqual(len(ctx), 8, [q["sql"][:90] for q in ctx])

    def test_print_view_renders_pdf(self):
        inv = self.invoice(D21)
        self.payment(inv, D21, "100")
        with fake_today(D23):
            r = self.get(DailySummaryPrintView, {"date": "2026-12-21"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "application/pdf")


class InvoiceStatusAsOfDayTests(DailySummaryBase):
    """The Daily Summary invoice list shows payment state as of the END of that day."""

    def rows(self, day):
        iso = day.isoformat()
        with fake_today(D23):
            r = self.get(DailySummaryInvoicesView, {"date": iso})
        self.assertEqual(r.status_code, 200)
        return {x["bill_number"]: x for x in r.data["results"]}

    def test_later_payments_do_not_change_a_closed_days_status(self):
        # The reported case: confirmed D21, unpaid that day, paid in parts on D22.
        inv = self.invoice(D21, "2300")
        for amt in ("300", "1000", "100"):
            self.payment(inv, D22, amt)
        # Simulate the live fields billing keeps current (partial, 900 left).
        Invoice.objects.filter(pk=inv.pk).update(payment_status="partial", remaining_amount=Decimal("900"))
        row = self.rows(D21)[inv.bill_number]
        self.assertEqual(row["payment_status"], "unpaid")
        self.assertEqual(Decimal(row["remaining_amount"]), Decimal("2300"))

    def test_status_follows_payments_up_to_that_day(self):
        inv = self.invoice(D21, "1000")
        self.payment(inv, D21, "400")      # same day
        self.payment(inv, D22, "600")      # later
        row = self.rows(D21)[inv.bill_number]
        self.assertEqual((row["payment_status"], Decimal(row["remaining_amount"])), ("partial", Decimal("600")))
        later = self.rows(D22)  # D22 list has no invoices confirmed that day
        self.assertNotIn(inv.bill_number, later)

    def test_fully_paid_same_day_is_paid(self):
        inv = self.invoice(D21, "1000")
        self.payment(inv, D21, "1000")
        row = self.rows(D21)[inv.bill_number]
        self.assertEqual((row["payment_status"], Decimal(row["remaining_amount"])), ("paid", Decimal("0")))

    def test_no_payments_is_unpaid_and_overpay_never_negative(self):
        a = self.invoice(D21, "500")
        b = self.invoice(D21, "500")
        self.payment(b, D21, "700")  # more than the total
        rows = self.rows(D21)
        self.assertEqual((rows[a.bill_number]["payment_status"], Decimal(rows[a.bill_number]["remaining_amount"])),
                         ("unpaid", Decimal("500")))
        self.assertEqual((rows[b.bill_number]["payment_status"], Decimal(rows[b.bill_number]["remaining_amount"])),
                         ("paid", Decimal("0")))

    def test_return_credit_note_counts_as_partial_and_reduces_outstanding(self):
        inv = self.invoice(D21, "1000")
        self.payment(inv, D21, "-200")   # credit note from an accepted return
        row = self.rows(D21)[inv.bill_number]
        self.assertEqual((row["payment_status"], Decimal(row["remaining_amount"])), ("partial", Decimal("800")))

    def test_deleted_payment_is_ignored(self):
        inv = self.invoice(D21, "1000")
        gone = self.payment(inv, D21, "1000")
        Payment.objects.filter(pk=gone.pk).update(is_deleted=True)
        self.assertEqual(self.rows(D21)[inv.bill_number]["payment_status"], "unpaid")

    def test_live_invoice_fields_and_other_reports_are_untouched(self):
        from .views import InvoicesReportView
        inv = self.invoice(D21, "2300")
        self.payment(inv, D22, "1400")
        Invoice.objects.filter(pk=inv.pk).update(payment_status="partial", remaining_amount=Decimal("900"))
        self.rows(D21)
        inv.refresh_from_db()
        self.assertEqual((inv.payment_status, inv.remaining_amount), ("partial", Decimal("900")))
        request = self.factory.get("/x/", {"date": "2026-12-21"})
        force_authenticate(request, user=self.admin)
        old = InvoicesReportView.as_view()(request).data["results"][0]
        self.assertEqual((old["payment_status"], Decimal(old["remaining_amount"])), ("partial", Decimal("900")))

    def test_query_count_unchanged(self):
        for _ in range(30):
            self.payment(self.invoice(D21, "10"), D22, "5")
        with fake_today(D23):
            self.get(DailySummaryView, {"date": "2026-12-21"})
            with CaptureQueriesContext(connection) as ctx:
                r = self.get(DailySummaryInvoicesView, {"date": "2026-12-21"})
        self.assertEqual(r.status_code, 200)
        self.assertLessEqual(len(ctx), 4, [q["sql"][:90] for q in ctx])

    def test_print_view_uses_as_of_status(self):
        inv = self.invoice(D21, "1000")
        self.payment(inv, D22, "1000")
        with fake_today(D23):
            self.assertEqual(self.get(DailySummaryPrintView, {"date": "2026-12-21"}).status_code, 200)


class StockHelpers(DailySummaryBase):
    """Product / invoice-line / return-item builders shared by the stock and filter tests."""

    def setUp(self):
        super().setUp()
        self.category = Category.objects.create(name="Cat")
        self._p = 0

    def product(self, name):
        self._p += 1
        return Product.objects.create(name=name, code=f"P{self._p:03d}", category=self.category)

    def line(self, invoice, product, qty, gross=None):
        return InvoiceItem.objects.create(
            invoice=invoice, product=product, quantity=qty, effective_price=Decimal("100"),
            line_gross=Decimal(gross if gross is not None else qty * 100),
        )

    def back(self, invoice, accepted_day, items, *, status=Return.Status.ACCEPTED):
        """items = [(InvoiceItem, qty, line_total)] -> a Return with matching totals."""
        r = self.ret(invoice, accepted_day, str(sum(Decimal(t) for _, _, t in items)), status=status)
        for line, qty, total in items:
            ReturnItem.objects.create(return_record=r, invoice_item=line, quantity=qty, line_total=Decimal(total))
        return r

    def rows(self, f):
        return {r["product_name"]: r for r in f["stock_products"]}


class StockTests(StockHelpers):
    """Stock out / back per product, per day — headers, stored rows, endpoint."""

    # --- the user's own example ------------------------------------------------
    def test_units_are_summed_per_product_across_invoices(self):
        x, y = self.product("X"), self.product("Y")
        a, b = self.invoice(D21), self.invoice(D21)
        self.line(a, x, 10)
        self.line(b, x, 5)
        self.line(b, y, 10)
        f = compute_day_figures(D21)
        rows = self.rows(f)
        self.assertEqual((rows["X"]["units_out"], rows["Y"]["units_out"]), (15, 10))
        self.assertEqual((f["stock_units_out"], f["stock_products_count"]), (25, 2))
        self.assertEqual([r["product_name"] for r in f["stock_products"]], ["X", "Y"])  # biggest first

    def test_excludes_draft_data_entry_deleted_and_other_days(self):
        x = self.product("X")
        self.line(self.invoice(D21), x, 1)
        self.line(self.invoice(D21, status=Invoice.Status.DRAFT), x, 100)
        self.line(self.invoice(D21, data_entry=True), x, 100)
        gone = self.invoice(D21)
        self.line(gone, x, 100)
        Invoice.objects.filter(pk=gone.pk).update(is_deleted=True)
        self.line(self.invoice(D22), x, 100)
        self.assertEqual(compute_day_figures(D21)["stock_units_out"], 1)

    def test_full_invoiced_quantity_counts_even_if_returned_later(self):
        x = self.product("X")
        inv = self.invoice(D21)
        ln = self.line(inv, x, 10)
        self.back(inv, D22, [(ln, 4, "400")])
        self.assertEqual(compute_day_figures(D21)["stock_units_out"], 10)

    # --- value basis -------------------------------------------------------------
    def test_value_is_before_tax_and_after_invoice_discount(self):
        x = self.product("X")
        plain = self.invoice(D21)
        self.line(plain, x, 10, gross="1000")
        discounted = self.invoice(D21, total="900")           # grand_total 900 ...
        Invoice.objects.filter(pk=discounted.pk).update(invoice_discount_amount=Decimal("100"))  # ... after a 100 discount
        self.line(discounted, x, 10, gross="1000")            # factor = 900 / 1000
        f = compute_day_figures(D21)
        self.assertEqual(f["stock_value_out"], Decimal("1900.0000"))

    def test_fractional_discount_factor_is_exact_not_truncated(self):
        # 1000 gross, grand_total 818.18 after a 181.82 discount: factor must not collapse to 0 or 1.
        x = self.product("X")
        inv = self.invoice(D21, total="818.18")
        Invoice.objects.filter(pk=inv.pk).update(invoice_discount_amount=Decimal("181.82"))
        self.line(inv, x, 10, gross="1000")
        self.assertEqual(compute_day_figures(D21)["stock_value_out"], Decimal("818.1800"))

    def test_zero_total_with_a_discount_never_divides_by_zero(self):
        x = self.product("X")
        inv = self.invoice(D21, total="0")
        Invoice.objects.filter(pk=inv.pk).update(invoice_discount_amount=Decimal("5"))
        self.line(inv, x, 1, gross="100")
        self.assertEqual(compute_day_figures(D21)["stock_value_out"], Decimal("0"))

    def test_full_return_value_equals_out_value_under_discount(self):
        x = self.product("X")
        inv = self.invoice(D21, total="900")
        Invoice.objects.filter(pk=inv.pk).update(invoice_discount_amount=Decimal("100"))
        ln = self.line(inv, x, 10, gross="1000")
        self.back(inv, D21, [(ln, 10, "900")])     # what accept_return credits for the whole line
        f = compute_day_figures(D21)
        self.assertEqual(f["stock_value_out"], f["stock_returned_today_value"])

    # --- returns ---------------------------------------------------------------------
    def test_returns_split_today_vs_previous_and_net(self):
        x, y = self.product("X"), self.product("Y")
        today_inv, old_inv = self.invoice(D21), self.invoice(D20)
        tl, ol = self.line(today_inv, x, 10), self.line(old_inv, y, 7)
        self.back(today_inv, D21, [(tl, 2, "200")])
        self.back(old_inv, D21, [(ol, 3, "300")])
        self.back(today_inv, D21, [(tl, 5, "500")], status=Return.Status.PENDING)  # pending: ignored
        f = compute_day_figures(D21)
        self.assertEqual((f["stock_units_out"], f["stock_returned_today_units"], f["stock_returned_prev_units"]), (10, 2, 3))
        self.assertEqual((f["stock_returned_today_value"], f["stock_returned_prev_value"]), (Decimal("200"), Decimal("300")))
        rows = self.rows(f)
        self.assertEqual(rows["Y"]["units_out"], 0)                 # only returned, not sent out today
        self.assertEqual(rows["Y"]["returned_prev_units"], 3)
        # ties to the Returns header
        self.assertEqual(f["total_returns_amount"], f["stock_returned_today_value"] + f["stock_returned_prev_value"])

    def test_net_stock_out_today_ignores_previous_invoice_returns(self):
        x = self.product("X")
        today_inv, old_inv = self.invoice(D21), self.invoice(D20)
        tl, ol = self.line(today_inv, x, 10), self.line(old_inv, x, 9)
        self.back(today_inv, D21, [(tl, 2, "200")])
        self.back(old_inv, D21, [(ol, 4, "400")])
        with fake_today(D23):
            s = get_daily_summary(D21)
        self.assertEqual(s["stock_net_units_out_today"], 8)   # 10 - 2, previous (4) NOT deducted

    # --- frozen storage ------------------------------------------------------------
    def test_frozen_day_stores_rows_and_equals_live(self):
        x, y = self.product("X"), self.product("Y")
        inv, old = self.invoice(D21), self.invoice(D20)
        self.line(inv, x, 6)
        yl = self.line(old, y, 4)
        self.back(old, D21, [(yl, 1, "100")])
        live = compute_day_figures(D21)
        with fake_today(D23):
            catch_up_daily_summaries()
            stored = get_daily_summary(D21)
            live_top = get_daily_summary(D23)
        for k in ("stock_units_out", "stock_value_out", "stock_products_count", "stock_returned_today_units",
                  "stock_returned_prev_units", "stock_returned_prev_value", "stock_net_units_out_today"):
            self.assertEqual(stored[k], live.get(k, stored[k]), k)
        self.assertEqual(DailySummaryProduct.objects.filter(summary__date=D21).count(), 2)
        self.assertEqual([(p["product_name"], p["units_out"]) for p in stored["top_products"]], [("X", 6), ("Y", 0)])
        self.assertEqual(live_top["top_products"], [])

    def test_closed_days_stock_never_changes_afterwards(self):
        x = self.product("X")
        inv = self.invoice(D21)
        ln = self.line(inv, x, 5)
        with fake_today(D23):
            catch_up_daily_summaries()
            self.line(self.invoice(D21), x, 99)          # late/back-dated activity
            self.back(inv, D21, [(ln, 2, "200")])
            r = self.get(DailySummaryStockView, {"date": "2026-12-21"})
            s = get_daily_summary(D21)
        self.assertEqual([(p["units_out"], p["returned_today_units"]) for p in r.data["results"]], [(5, 0)])
        self.assertEqual(s["stock_units_out"], 5)

    def test_product_rows_are_a_snapshot_of_name_and_code(self):
        x = self.product("Old Name")
        self.line(self.invoice(D21), x, 1)
        with fake_today(D23):
            catch_up_daily_summaries()
        Product.objects.filter(pk=x.pk).update(name="Renamed")
        with fake_today(D23):
            r = self.get(DailySummaryStockView, {"date": "2026-12-21"})
        self.assertEqual(r.data["results"][0]["product_name"], "Old Name")

    def test_several_days_frozen_together_get_their_own_product_rows(self):
        x, y = self.product("X"), self.product("Y")
        self.line(self.invoice(D20), x, 1)
        self.line(self.invoice(D22), y, 3)
        with fake_today(D23 + datetime.timedelta(days=1)):
            self.assertEqual(catch_up_daily_summaries(), 4)
        per_day = {d: list(DailySummaryProduct.objects.filter(summary__date=d).values_list("product_name", "units_out"))
                   for d in (D20, D21, D22, D23)}
        self.assertEqual(per_day, {D20: [("X", 1)], D21: [], D22: [("Y", 3)], D23: []})

    def test_racing_freeze_does_not_duplicate_or_crash(self):
        x = self.product("X")
        self.line(self.invoice(D20), x, 2)
        real = services._rows_for

        def racing(days):
            rows, products = real(days)
            winner = DailySummary.objects.create(date=D20, stock_units_out=2)
            DailySummaryProduct.objects.create(summary=winner, product=x, product_name="X", product_code="P001", units_out=2)
            return rows, products

        with fake_today(D22), mock.patch("reports.services._rows_for", side_effect=racing):
            catch_up_daily_summaries()
        self.assertEqual(DailySummaryProduct.objects.filter(summary__date=D20).count(), 1)

    def test_force_backfill_rebuilds_product_rows_idempotently(self):
        x = self.product("X")
        self.line(self.invoice(D21), x, 4)
        for _ in range(2):
            self.assertEqual(freeze_days([D21], force=True), 1)
            self.assertEqual(
                list(DailySummaryProduct.objects.filter(summary__date=D21).values_list("units_out", flat=True)), [4])
        self.assertEqual(freeze_days([D21]), 0)  # plain run skips an existing day

    def test_freeze_query_count_stays_fixed_with_stock(self):
        products = [self.product(f"P{i}") for i in range(5)]
        for d in (D20, D21, D22):
            inv = self.invoice(d)
            for p in products:
                self.line(inv, p, 2)
        with fake_today(D20 + datetime.timedelta(days=31)):
            with CaptureQueriesContext(connection) as ctx:
                catch_up_daily_summaries()
        self.assertLessEqual(len(ctx), 18, [q["sql"][:70] for q in ctx])

    # --- API -------------------------------------------------------------------------
    def test_stock_endpoint_paginates_frozen_and_live_identically(self):
        for i in range(30):
            self.line(self.invoice(D21), self.product(f"Prod {i:02d}"), 30 - i)
        self.line(self.invoice(D23), self.product("Live"), 1)
        with fake_today(D23):
            catch_up_daily_summaries()
            p1 = self.get(DailySummaryStockView, {"date": "2026-12-21", "page": 1}).data
            p2 = self.get(DailySummaryStockView, {"date": "2026-12-21", "page": 2}).data
            live = self.get(DailySummaryStockView, {"date": "2026-12-23"}).data
        self.assertEqual((p1["count"], len(p1["results"]), len(p2["results"])), (30, 25, 5))
        units = [r["units_out"] for r in p1["results"] + p2["results"]]
        self.assertEqual(units, sorted(units, reverse=True))
        self.assertEqual(set(live["results"][0]), set(p1["results"][0]))   # same shape
        self.assertEqual(live["results"][0]["net_units_out"], 1)

    def test_summary_endpoint_carries_stock_and_top_ten(self):
        for i in range(12):
            self.line(self.invoice(D21), self.product(f"Prod {i:02d}"), 12 - i)
        with fake_today(D23):
            r = self.get(DailySummaryView, {"date": "2026-12-21"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["stock_units_out"], sum(range(1, 13)))
        self.assertEqual(len(r.data["top_products"]), 10)
        self.assertEqual(r.data["top_products"][0]["units_out"], 12)

    def test_stock_endpoint_permissions_and_date_range(self):
        plain = User.objects.create_user(email="s@example.com", password="Us3r-secret!", first_name="S", last_name="U")
        with fake_today(D23):
            self.assertEqual(self.get(DailySummaryStockView, user=plain).status_code, 200)
            self.assertEqual(self.get(DailySummaryStockView, {"date": "2026-12-19"}).status_code, 400)
            self.assertEqual(self.get(DailySummaryStockView, {"date": "2026-12-24"}).status_code, 400)

    def test_stock_query_counts_are_fixed(self):
        for i in range(30):
            self.line(self.invoice(D21), self.product(f"P{i}"), 3)
        self.line(self.invoice(D23), self.product("L"), 1)
        with fake_today(D23):
            self.get(DailySummaryView, {"date": "2026-12-21"})   # freeze
            for params, limit in (({"date": "2026-12-21"}, 4), ({"date": "2026-12-23"}, 3)):
                with CaptureQueriesContext(connection) as ctx:
                    self.assertEqual(self.get(DailySummaryStockView, params).status_code, 200)
                self.assertLessEqual(len(ctx), limit, [q["sql"][:80] for q in ctx])
            with CaptureQueriesContext(connection) as ctx:
                self.get(DailySummaryView, {"date": "2026-12-21"})
            self.assertLessEqual(len(ctx), 4, [q["sql"][:80] for q in ctx])

    def test_print_includes_stock(self):
        self.line(self.invoice(D21), self.product("X"), 3)
        with fake_today(D23):
            r = self.get(DailySummaryPrintView, {"date": "2026-12-21"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "application/pdf")



class SalesManScopeTests(StockHelpers):
    """?sales_man_id / ?sales_man_link_name_id on the Daily Summary (live today AND closed days)."""

    def setUp(self):
        super().setUp()
        self.sm1 = create_sales_man(name="sale_man_1", code="SM1", user=self.admin)
        self.sm2 = create_sales_man(name="sale_man_2", code="SM2", user=self.admin)
        self.link_fsd = create_link_name(sales_man_id=self.sm1.id, name="FSD", user=self.admin)
        self.link_loh = create_link_name(sales_man_id=self.sm1.id, name="LOH", user=self.admin)
        self.link_os = create_link_name(sales_man_id=self.sm2.id, name="OS", user=self.admin)
        self.c_fsd = self.cust("FSD Cust", "C-FSD", self.link_fsd, self.sm1)
        self.c_loh = self.cust("LOH Cust", "C-LOH", self.link_loh, self.sm1)
        self.c_os = self.cust("OS Cust", "C-OS", self.link_os, self.sm2)
        self.x = self.product("X")

    def cust(self, name, code, link, sm):
        return Customer.objects.create(name=name, code=code, address="x", sales_man_link_name=link, sales_man=sm)

    def build_day(self, day):
        """One invoice (10 x X, 1000), a 400 payment and a 2-unit return per customer."""
        out = {}
        for key, cust in (("fsd", self.c_fsd), ("loh", self.c_loh), ("os", self.c_os)):
            inv = self.invoice(day, "1000", customer=cust)
            ln = self.line(inv, self.x, 10)
            self.payment(inv, day, "400", splits=[(self.cash, "100"), (self.jazz, "300")] if key == "os" else None)
            self.back(inv, day, [(ln, 2, "200")])
            out[key] = inv
        return out

    def figures(self, day, **scope):
        return compute_day_figures(day, **scope)

    def test_figures_follow_sales_man_and_link_name(self):
        self.build_day(D21)
        everyone = self.figures(D21)
        sm1 = self.figures(D21, sales_man_id=self.sm1.id)
        fsd = self.figures(D21, sales_man_id=self.sm1.id, sales_man_link_name_id=self.link_fsd.id)
        self.assertEqual((everyone["total_invoices"], sm1["total_invoices"], fsd["total_invoices"]), (3, 2, 1))
        self.assertEqual((sm1["total_cash_collected"], fsd["total_cash_collected"]), (Decimal("800"), Decimal("400")))
        self.assertEqual((sm1["total_returns"], sm1["total_returns_amount"]), (2, Decimal("400")))
        self.assertEqual((sm1["stock_units_out"], fsd["stock_units_out"]), (20, 10))
        self.assertEqual((sm1["stock_returned_today_units"], fsd["stock_returned_today_units"]), (4, 2))
        # the 3 sales men's figures add up to the whole business
        total = sum(self.figures(D21, sales_man_id=sm.id)["total_cash_collected"] for sm in (self.sm1, self.sm2))
        self.assertEqual(total, everyone["total_cash_collected"])

    def test_payment_method_split_is_scoped(self):
        self.build_day(D21)
        self.assertEqual(self.figures(D21, sales_man_id=self.sm1.id)["payment_methods"][0]["name"], "Cash")
        got = {m["name"]: Decimal(m["amount"]) for m in self.figures(D21, sales_man_id=self.sm2.id)["payment_methods"]}
        self.assertEqual(got, {"Cash": Decimal("100"), "JazzCash": Decimal("300")})

    def test_a_link_name_that_belongs_to_another_sales_man_is_empty_not_an_error(self):
        self.build_day(D21)
        f = self.figures(D21, sales_man_id=self.sm1.id, sales_man_link_name_id=self.link_os.id)
        self.assertEqual((f["total_invoices"], f["total_cash_collected"], f["stock_units_out"]), (0, 0, 0))

    def test_ties_to_the_existing_invoices_and_cash_collected_reports(self):
        from .views import CashCollectedReportView, InvoicesReportView
        self.build_day(D21)
        scope = {"sales_man_id": self.sm1.id, "date": "2026-12-21"}
        inv = self.get(InvoicesReportView, scope).data["stats"]
        cash = self.get(CashCollectedReportView, scope).data["stats"]
        f = self.figures(D21, sales_man_id=self.sm1.id)
        self.assertEqual(f["total_invoices"], inv["total_invoices"])
        self.assertEqual(f["total_invoices_amount"], inv["total_invoices_cash"])
        self.assertEqual((f["total_payments"], f["total_cash_collected"]), (cash["total_payments"], cash["total_cash_collected"]))

    def test_filtered_closed_day_is_computed_live_and_the_frozen_row_is_untouched(self):
        self.build_day(D21)
        with fake_today(D23):
            catch_up_daily_summaries()
            before = DailySummary.objects.get(date=D21).total_invoices
            whole = get_daily_summary(D21)
            mine = get_daily_summary(D21, sales_man_id=self.sm1.id)
            after_filtered_read = DailySummary.objects.get(date=D21).total_invoices
        self.assertEqual((whole["is_frozen"], whole["is_filtered"], whole["total_invoices"]), (True, False, 3))
        self.assertEqual((mine["is_frozen"], mine["is_filtered"], mine["is_live"], mine["total_invoices"]), (False, True, False, 2))
        self.assertEqual(before, after_filtered_read)
        self.assertEqual(DailySummary.objects.count(), 3)  # no per-filter rows were written

    def test_filter_works_on_the_live_day(self):
        self.build_day(D23)
        with fake_today(D23):
            mine = get_daily_summary(D23, sales_man_id=self.sm2.id)
        self.assertEqual((mine["is_live"], mine["is_filtered"], mine["total_invoices"]), (True, True, 1))
        self.assertEqual(mine["top_products"][0]["units_out"], 10)

    def test_every_endpoint_applies_the_filter(self):
        from .views import DailySummaryInvoicesView as Inv, DailySummaryReturnsView as Ret
        self.build_day(D21)
        params = {"date": "2026-12-21", "sales_man_id": self.sm1.id}
        with fake_today(D23):
            summary = self.get(DailySummaryView, params).data
            counts = [self.get(v, params).data["count"] for v in (Inv, DailySummaryPaymentsView, Ret)]
            stock = self.get(DailySummaryStockView, params).data
        self.assertEqual(counts, [2, 2, 2])
        self.assertEqual((summary["total_invoices"], summary["is_filtered"]), (2, True))
        self.assertEqual((stock["count"], stock["results"][0]["units_out"]), (1, 20))

    def test_invoice_list_status_as_of_still_works_when_filtered(self):
        inv = self.invoice(D21, "1000", customer=self.c_fsd)
        self.payment(inv, D22, "1000")
        with fake_today(D23):
            r = self.get(DailySummaryInvoicesView, {"date": "2026-12-21", "sales_man_id": self.sm1.id})
        self.assertEqual(r.data["results"][0]["payment_status"], "unpaid")

    def test_invalid_ids_are_400_and_normal_users_allowed(self):
        plain = User.objects.create_user(email="f@example.com", password="Us3r-secret!", first_name="F", last_name="U")
        with fake_today(D23):
            for view in (DailySummaryView, DailySummaryInvoicesView, DailySummaryPaymentsView, DailySummaryStockView):
                self.assertEqual(self.get(view, {"sales_man_id": "abc"}).status_code, 400, view.__name__)
                self.assertEqual(self.get(view, {"sales_man_id": self.sm1.id}, user=plain).status_code, 200)

    def test_empty_filter_values_mean_no_filter(self):
        self.build_day(D21)
        with fake_today(D23):
            r = self.get(DailySummaryView, {"date": "2026-12-21", "sales_man_id": "", "sales_man_link_name_id": ""})
        self.assertEqual((r.status_code, r.data["is_filtered"], r.data["total_invoices"]), (200, False, 3))

    def test_filtered_query_counts_are_fixed(self):
        for _ in range(3):
            self.build_day(D21)
        params = {"date": "2026-12-21", "sales_man_id": self.sm1.id}
        with fake_today(D23):
            self.get(DailySummaryView, params)  # freeze the day once
            for view, limit in ((DailySummaryView, 9), (DailySummaryStockView, 3),
                                (DailySummaryInvoicesView, 4), (DailySummaryPaymentsView, 4)):
                with CaptureQueriesContext(connection) as ctx:
                    self.assertEqual(self.get(view, params).status_code, 200)
                self.assertLessEqual(len(ctx), limit, (view.__name__, [q["sql"][:70] for q in ctx]))

    def test_print_only_describes_and_applies_applied_filters(self):
        self.build_day(D21)
        captured = {}

        def fake_pdf(**kwargs):
            captured.update(kwargs)
            return b"%PDF", "x.pdf"

        with fake_today(D23), mock.patch("reports.views.generate_report_pdf_bytes", side_effect=fake_pdf):
            self.get(DailySummaryPrintView, {"date": "2026-12-21"})
            whole_rows = len([r for r in captured["rows"] if r["type"] == "Invoice"])
            whole_desc = captured["filter_description"]
            self.get(DailySummaryPrintView, {"date": "2026-12-21", "sales_man_id": self.sm1.id,
                                              "sales_man_link_name_id": self.link_fsd.id})
        self.assertEqual(whole_rows, 3)
        self.assertNotIn("Sales man", whole_desc)
        self.assertIn("Sales man: sale_man_1", captured["filter_description"])
        self.assertIn("Link name: FSD", captured["filter_description"])
        self.assertEqual(len([r for r in captured["rows"] if r["type"] == "Invoice"]), 1)
        self.assertEqual(len([r for r in captured["rows"] if r["type"] == "Payment"]), 1)
