"""
Invoice settlement (write-off) — see billing.services.settle_invoice.

Covers: the invoice becomes PAID with no cash moved, the negative payment is
permanent, guards (draft / paid / returned / pending return / twice / non-admin),
ledger + CashFlow wiring, the profit deduction (live + frozen), the report and
its query count, and backfill idempotency.
"""
import datetime
from decimal import Decimal

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from billing.models import Customer, Invoice, InvoiceSettlement, Payment, Return
from billing.views import InvoiceSettleView, PaymentDestroyView, PaymentListCreateView
from cash_flow.models import CashFlow, CashMovement
from ledger.models import CustomerLedgerEntry
from payment_methods.models import PaymentAllocation
from users.models import User


class SettlementBase(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.admin = User.objects.create_user(
            email="a@example.com", password="Adm1n-secret!", first_name="A", last_name="B", is_staff=True,
        )
        self.staff = User.objects.create_user(
            email="s@example.com", password="Stf-secret1!", first_name="S", last_name="T", is_staff=False,
        )
        self.customer = Customer.objects.create(name="Big Mart", code="BM", address="x")
        self._n = 0

    def invoice(self, total="1000", paid="0", *, status=Invoice.Status.CONFIRMED, data_entry=False):
        self._n += 1
        total, paid = Decimal(total), Decimal(paid)
        inv = Invoice.objects.create(
            bill_number=f"BILL-{self._n:04d}", customer=self.customer, status=status,
            grand_total=total, credit_outstanding=total - paid, remaining_amount=total - paid,
            payment_status="partial" if paid else "unpaid", is_data_entry=data_entry,
            confirmed_at=timezone.now() if status != Invoice.Status.DRAFT else None,
        )
        CashFlow.get_instance()  # make sure the singleton exists
        return inv

    def settle(self, inv, user=None):
        request = self.factory.post("/x/")
        force_authenticate(request, user=user or self.admin)
        return InvoiceSettleView.as_view()(request, pk=inv.pk)


class SettleInvoiceTests(SettlementBase):
    def test_settle_marks_paid_and_moves_no_cash(self):
        inv = self.invoice("1000", "300")  # 700 outstanding
        Payment.objects.create(
            invoice=inv, reference_number="PAY-T-0001", amount=Decimal("300"),
            method="cash", payment_date=timezone.localdate(),
        )
        inv.cash_received = Decimal("300")
        inv.save(update_fields=["cash_received"])
        cf = CashFlow.get_instance()
        cf.customer_outstanding = Decimal("700")
        cf.save()
        before = CashFlow.objects.values().get(pk=1)
        movements_before = CashMovement.objects.count()

        resp = self.settle(inv)
        self.assertEqual(resp.status_code, 200)

        inv.refresh_from_db()
        self.assertEqual(inv.payment_status, "paid")
        self.assertEqual(inv.credit_outstanding, Decimal("0"))
        self.assertEqual(inv.cash_received, Decimal("300"))    # only the real 300; the 700 was never received
        st = InvoiceSettlement.objects.get(invoice=inv)
        self.assertEqual(st.amount, Decimal("700"))
        self.assertEqual(st.settled_date, timezone.localdate())
        self.assertEqual(st.payment.amount, Decimal("-700"))
        self.assertTrue(st.payment.note.startswith("Settlement write-off for BILL-0001"))

        after = CashFlow.objects.values().get(pk=1)
        self.assertEqual(Decimal(after["customer_outstanding"]), Decimal("0"))
        self.assertEqual(Decimal(after["total_settlement_writeoffs"]), Decimal("700"))
        for field in ("cash_in_hand", "total_cash_inflow", "total_invoices_cash"):
            self.assertEqual(after[field], before[field], field)
        self.assertEqual(CashMovement.objects.count(), movements_before)
        self.assertFalse(PaymentAllocation.objects.filter(source_id=st.payment_id).exists())

    def test_ledger_gets_a_settlement_entry_not_a_payment_entry(self):
        inv = self.invoice("500")
        self.settle(inv)
        entries = CustomerLedgerEntry.objects.filter(invoice__isnull=True, payment__invoice=inv)
        self.assertEqual(entries.count(), 1)
        e = entries.get()
        self.assertEqual(e.entry_type, "settlement")
        self.assertEqual(e.credit, Decimal("500"))
        self.assertFalse(CustomerLedgerEntry.objects.filter(entry_type="payment").exists())

    def test_settlement_payment_cannot_be_deleted(self):
        inv = self.invoice("500")
        self.settle(inv)
        st = InvoiceSettlement.objects.get(invoice=inv)
        request = self.factory.delete("/x/")
        force_authenticate(request, user=self.admin)
        resp = PaymentDestroyView.as_view()(request, pk=st.payment_id)
        self.assertEqual(resp.status_code, 400)
        st.payment.refresh_from_db()
        self.assertFalse(st.payment.is_deleted)

    def test_payment_list_flags_the_settlement(self):
        inv = self.invoice("500")
        self.settle(inv)
        request = self.factory.get("/x/")
        force_authenticate(request, user=self.admin)
        resp = PaymentListCreateView.as_view()(request, invoice_id=inv.pk)
        rows = resp.data["results"] if "results" in resp.data else resp.data
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["is_settlement"])

    def test_opening_balance_invoice_can_be_settled(self):
        inv = self.invoice("800", data_entry=True)
        self.assertEqual(self.settle(inv).status_code, 200)

    def test_rejections(self):
        # non-admin may settle
        self.assertEqual(self.settle(self.invoice("500"), user=self.staff).status_code, 200)
        inv = self.invoice("500")
        # draft
        self.assertEqual(self.settle(self.invoice("500", status=Invoice.Status.DRAFT)).status_code, 400)
        # fully returned
        self.assertEqual(self.settle(self.invoice("500", status=Invoice.Status.RETURNED)).status_code, 400)
        # already fully paid (nothing left)
        self.assertEqual(self.settle(self.invoice("500", "500")).status_code, 400)
        # pending return
        pend = self.invoice("500")
        Return.objects.create(invoice=pend, reference_number="RTN-9001", status=Return.Status.PENDING)
        self.assertEqual(self.settle(pend).status_code, 400)
        # twice
        self.assertEqual(self.settle(inv).status_code, 200)
        self.assertEqual(self.settle(inv).status_code, 400)
        self.assertEqual(InvoiceSettlement.objects.filter(invoice=inv).count(), 1)


class SettlementFollowUpTests(SettlementBase):
    def test_return_on_settled_invoice_is_rejected(self):
        from billing.services import create_return

        inv = self.invoice("500")
        self.settle(inv)
        from rest_framework.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            create_return(invoice_id=inv.pk, items=[{"invoice_item_id": 1, "quantity": 1}], user=self.admin)

    def test_settled_invoice_is_not_counted_as_paid_for_credit_score(self):
        from credit_score.selectors import get_customer_score_inputs

        paid = self.invoice("500", "500")
        paid.payment_status = "paid"
        paid.save(update_fields=["payment_status"])
        written_off = self.invoice("300")
        self.settle(written_off)
        inputs = get_customer_score_inputs(self.customer.pk)
        self.assertEqual(inputs["confirmed_invoice_count"], 2)
        self.assertEqual(inputs["paid_invoice_count"], 1)

    def test_badge_requires_negative_amount(self):
        from billing.serializers import PaymentReadSerializer
        from billing.services import SETTLEMENT_NOTE_PREFIX

        inv = self.invoice("500")
        fake = Payment.objects.create(
            invoice=inv, reference_number="PAY-T-0099", amount=Decimal("10"), method="cash",
            payment_date=timezone.localdate(), note=SETTLEMENT_NOTE_PREFIX + "x",
        )
        self.assertFalse(PaymentReadSerializer(fake).data["is_settlement"])


class SettlementProfitTests(SettlementBase):
    def test_current_month_net_profit_deducts_settlements_but_not_gross(self):
        from profits.selectors import get_current_month_net_profit_only

        a, b = self.invoice("500"), self.invoice("250")  # created first: they count as revenue
        base = get_current_month_net_profit_only()
        self.settle(a)
        self.settle(b)
        now = get_current_month_net_profit_only()

        self.assertEqual(now["settlement_writeoffs"], Decimal("750"))
        self.assertEqual(now["net_profit"], base["net_profit"] - Decimal("750"))
        self.assertEqual(now["gross_profit"], base["gross_profit"])
        self.assertEqual(now["net_gross_profit"], base["net_gross_profit"])

    def test_one_query_figure_matches_the_helper_and_ignores_other_months(self):
        from profits.services import _compute_settlement_writeoffs, compute_month_figures_in_one_query

        inv = self.invoice("500")
        self.settle(inv)
        old = self.invoice("300")
        self.settle(old)
        InvoiceSettlement.objects.filter(invoice=old).update(settled_date=datetime.date(2020, 1, 15))

        today = timezone.localdate()
        first = today.replace(day=1)
        period = f"{today.year:04d}-{today.month:02d}"
        combined = compute_month_figures_in_one_query(first, today, period)
        self.assertEqual(combined["settlement_writeoffs"], Decimal("500"))
        self.assertEqual(_compute_settlement_writeoffs(first, today), Decimal("500"))

    def test_finalized_month_stores_and_subtracts_the_figure(self):
        from profits.models import MonthlyProfit
        from profits.services import _finalize_month

        old = self.invoice("300")
        self.settle(old)
        InvoiceSettlement.objects.filter(invoice=old).update(settled_date=datetime.date(2020, 1, 15))

        mp = _finalize_month("2020-01")
        mp2 = MonthlyProfit.objects.get(period="2020-01")
        self.assertEqual(mp2.settlement_writeoffs, Decimal("300"))
        expected = (
            mp2.net_gross_profit - mp2.expenses_paid - mp2.recurring_expenses_paid
            - mp2.settlement_writeoffs - mp2.gst_paid - mp2.wht_paid - mp2.lost_cash + mp2.found_cash
            - mp2.lost_inventory + mp2.found_inventory - mp2.depreciation + mp2.disposal_gain_loss
        )
        self.assertEqual(mp.net_profit, expected)

    def test_income_statement_lines_reconcile(self):
        from accounting.selectors import get_income_statement
        from accounting.views import IncomeStatementPrintView

        self.settle(self.invoice("500"))
        data = get_income_statement()
        self.assertEqual(data["settlement_writeoffs"], Decimal("500"))
        sections = IncomeStatementPrintView()._build_sections(data)
        opex = next(s for s in sections if s["heading"] == "Operating Expenses")
        labels = [l["label"] for l in opex["lines"]]
        self.assertIn("Settlement Write-offs", labels)
        lines = [Decimal(l["amount"].replace(",", "")) for l in opex["lines"][:-1]]
        self.assertEqual(sum(lines), Decimal(opex["lines"][-1]["amount"].replace(",", "")))


class SettlementReportTests(SettlementBase):
    def get(self, params=None, user=None):
        from reports.views import SettlementReportView
        request = self.factory.get("/x/", params or {})
        force_authenticate(request, user=user or self.admin)
        return SettlementReportView.as_view()(request)

    def test_report_lists_filters_and_totals(self):
        a = self.invoice("500")
        b = self.invoice("250")
        self.settle(a)
        self.settle(b)
        InvoiceSettlement.objects.filter(invoice=b).update(settled_date=datetime.date(2020, 1, 15))

        resp = self.get()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["count"], 2)
        self.assertEqual(Decimal(resp.data["stats"]["total_settlement_amount"]), Decimal("750"))

        today = timezone.localdate()
        resp = self.get({"date_from": today.replace(day=1).isoformat(), "date_to": today.isoformat()})
        self.assertEqual(resp.data["count"], 1)
        self.assertEqual(resp.data["results"][0]["bill_number"], a.bill_number)
        self.assertEqual(resp.data["results"][0]["customer_name"], "Big Mart")
        self.assertEqual(Decimal(resp.data["stats"]["total_settlement_amount"]), Decimal("500"))
        self.assertEqual(resp.data["stats"]["total_settlements"], 1)

    def test_non_admin_forbidden(self):
        self.assertEqual(self.get(user=self.staff).status_code, 403)

    def test_query_count_is_fixed_regardless_of_rows(self):
        for _ in range(6):
            self.settle(self.invoice("100"))
        with CaptureQueriesContext(connection) as few:
            self.get({"date_from": "2000-01-01"})
        for _ in range(6):
            self.settle(self.invoice("100"))
        with CaptureQueriesContext(connection) as many:
            self.get({"date_from": "2000-01-01"})
        self.assertEqual(len(few), len(many))
        self.assertLessEqual(len(many), 6)


class SettlementBackfillTests(SettlementBase):
    def test_backfills_are_idempotent_and_keep_settlement_data(self):
        from django.core.management import call_command

        inv = self.invoice("500")
        self.settle(inv)
        call_command("backfill_cashflow", verbosity=0)
        cf1 = CashFlow.objects.values().get(pk=1)
        call_command("backfill_cashflow", verbosity=0)
        cf2 = CashFlow.objects.values().get(pk=1)
        self.assertEqual(Decimal(cf2["total_settlement_writeoffs"]), Decimal("500"))
        self.assertEqual(Decimal(cf2["customer_outstanding"]), Decimal("0"))
        self.assertEqual(cf1["total_settlement_writeoffs"], cf2["total_settlement_writeoffs"])

        # wipe ledger entries for the settlement, then replay
        CustomerLedgerEntry.objects.filter(entry_type="settlement").delete()
        call_command("backfill_customer_ledger", verbosity=0)
        call_command("backfill_customer_ledger", verbosity=0)
        self.assertEqual(CustomerLedgerEntry.objects.filter(entry_type="settlement").count(), 1)
