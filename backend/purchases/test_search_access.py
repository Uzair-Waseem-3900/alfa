"""Normal users may search suppliers and shelves (names only) — nothing else."""
from django.test import TestCase
from rest_framework.test import APIClient

from users.models import User

from .models import Category, Shelf, Supplier

SUPPLIERS = "/api/suppliers/"
SHELVES = "/api/shelves/"
CATEGORIES = "/api/categories/"


class NormalUserSearchAccessTests(TestCase):
    def setUp(self):
        user = User.objects.create_user(
            email="u@example.com", password="N0rmal-secret!", first_name="N", last_name="U",
        )
        self.api = APIClient()
        self.api.force_authenticate(user)
        self.supplier = Supplier.objects.create(name="Ali Traders", code="ALI")
        self.shelf = Shelf.objects.create(name="Shelf A")
        self.category = Category.objects.create(name="Tools")

    def rows(self, url):
        response = self.api.get(url)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        return body["results"] if isinstance(body, dict) else body

    def test_search_returns_names_only(self):
        self.assertEqual(set(self.rows(f"{SUPPLIERS}?search=ali")[0]), {"id", "name", "code"})
        for row in self.rows(SHELVES):
            self.assertEqual(set(row), {"id", "name"})
        self.assertEqual(self.rows(CATEGORIES), [{"id": self.category.id, "name": "Tools"}])

    def test_cannot_write_or_open_one(self):
        for url, pk in ((SUPPLIERS, self.supplier.id), (SHELVES, self.shelf.id), (CATEGORIES, self.category.id)):
            self.assertEqual(self.api.post(url, {"name": "X", "code": "X"}).status_code, 403)
            self.assertEqual(self.api.get(f"{url}{pk}/").status_code, 403)
            self.assertEqual(self.api.delete(f"{url}{pk}/").status_code, 403)
        self.assertEqual(self.api.get("/api/orders/").status_code, 403)
