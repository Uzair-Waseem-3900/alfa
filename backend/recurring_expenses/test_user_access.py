"""
Normal users (not staff) may view and create expenses, categories and
recurring templates, post dues and record payments — never edit or delete.
"""
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from cash_flow import views as expense_views
from payment_methods.models import PaymentMethod
from users.models import User

from . import views


class NormalUserExpenseAccessTests(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.user = User.objects.create_user(
            email="u@example.com", password="N0rmal-secret!", first_name="N", last_name="U",
        )
        self.admin = User.objects.create_user(
            email="a@example.com", password="Adm1n-secret!", first_name="A", last_name="D", is_staff=True,
        )
        self.cash = PaymentMethod.objects.get_or_create(name="Cash", defaults={"balance": Decimal("100000")})[0]

    def call(self, view, method, user=None, data=None, **kwargs):
        request = getattr(self.factory, method)("/x/", data, format="json")
        force_authenticate(request, user=user or self.user)
        response = view.as_view()(request, **kwargs)
        response.render()
        return response

    def assert_no_edit_or_delete(self, view, pk):
        allowed = view.http_method_names
        for method in ("patch", "put", "delete"):
            if method in allowed and hasattr(view, method):
                self.assertEqual(self.call(view, method, data={"name": "x"}, pk=pk).status_code, 403, (view, method))

    def created(self, view, data):
        response = self.call(view, "post", data=data)
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def split(self, amount):
        return [{"payment_method": self.cash.id, "amount": amount}]

    def test_expenses_and_categories(self):
        today = timezone.localdate().isoformat()
        category = self.created(expense_views.ExpenseCategoryListCreateView, {"name": "Fuel"})
        expense = self.created(expense_views.ExpenseListCreateView, {
            "name": "Petrol", "category": category["id"], "amount": "100",
            "expense_date": today, "method_allocations": self.split("100"),
        })
        for view in (expense_views.ExpenseListCreateView, expense_views.ExpenseCategoryListCreateView,
                     expense_views.ExpenseSummaryView):
            self.assertEqual(self.call(view, "get").status_code, 200)
        self.assertEqual(
            self.call(expense_views.ExpenseRetrieveUpdateDestroyView, "get", pk=expense["id"]).status_code, 200)
        self.assert_no_edit_or_delete(expense_views.ExpenseRetrieveUpdateDestroyView, expense["id"])
        self.assert_no_edit_or_delete(expense_views.ExpenseCategoryRetrieveUpdateDestroyView, category["id"])
        self.assertEqual(self.call(expense_views.ExpenseRetrieveUpdateDestroyView, "delete",
                                   user=self.admin, pk=expense["id"]).status_code, 200)

    def test_rest_of_cash_flow_stays_admin_only(self):
        for view in (expense_views.CashFlowStatsView, expense_views.ExpensesBreakdownView,
                     expense_views.GrossProfitTrendView):
            self.assertEqual(self.call(view, "get").status_code, 403, view)

    def test_recurring_flow(self):
        today = timezone.localdate()
        period = today.strftime("%Y-%m")
        category = self.created(views.RecurringExpenseCategoryListCreateView, {"name": "Rent"})
        template = self.created(views.RecurringExpenseListCreateView, {
            "name": "Shop rent", "category": category["id"], "amount": "500",
            "start_date": today.replace(day=1).isoformat(),
        })
        due = self.created(views.RecurringExpenseAssignmentListCreateView,
                           {"recurring_expense": template["id"], "period": period})
        payment = self.created(views.RecurringExpenseAssignmentPaymentListCreateView, {
            "assignment": due["id"], "amount": "200", "payment_date": today.isoformat(),
            "method_allocations": self.split("200"),
        })
        self.assertEqual(self.call(views.RecurringExpenseAssignmentBulkCreateView, "post",
                                   data={"period": period}).status_code, 201)
        for view in (views.RecurringExpenseFlowStatsView, views.RecurringExpenseMonthlyStatsListView,
                     views.RecurringExpenseAssignmentListCreateView,
                     views.RecurringExpenseAssignmentPaymentListCreateView):
            self.assertEqual(self.call(view, "get").status_code, 200, view)
        for view, pk in [
            (views.RecurringExpenseCategoryRetrieveUpdateDestroyView, category["id"]),
            (views.RecurringExpenseRetrieveUpdateDestroyView, template["id"]),
            (views.RecurringExpenseAssignmentRetrieveDestroyView, due["id"]),
            (views.RecurringExpenseAssignmentPaymentRetrieveDestroyView, payment["id"]),
        ]:
            self.assert_no_edit_or_delete(view, pk)
