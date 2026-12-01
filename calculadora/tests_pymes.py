from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.db import connection
from django.http import QueryDict
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from calculadora import pymes_services as svc
from calculadora.models import (
    PersonalWalletMovement,
    PymeAuditLog,
    PymeBusiness,
    PymeClient,
    PymeCost,
    PymeCostCategory,
    PymePayment,
    PymeProduct,
    PymeSale,
    PymeStockMovement,
    PymeSupply,
)

D = Decimal


class ParsingTests(TestCase):
    def test_money_formats(self):
        cases = {
            "1500": D("1500"), "1.500": D("1500"), "1,500": D("1500"), "1.500,50": D("1500.50"),
            "1,500.50": D("1500.50"), "$ 2.000": D("2000"), "12,5": D("12.5"), "12.5": D("12.5"), "0": D("0"),
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(svc.parse_money(raw, label="X"), expected)

    def test_money_rejects_garbage_and_negatives(self):
        for raw in ["abc", "-100", "1..2", "nan", "inf"]:
            with self.subTest(raw=raw), self.assertRaises(svc.FieldError):
                svc.parse_money(raw, label="Importe")
        with self.assertRaises(svc.FieldError):
            svc.parse_money("0", label="Importe", allow_zero=False)
        with self.assertRaises(svc.FieldError):
            svc.parse_money("", label="Importe")
        self.assertEqual(svc.parse_money("", label="X", required=False), D("0"))

    def test_quantity_comma_and_dot_are_decimals(self):
        self.assertEqual(svc.parse_quantity("1,5", label="Q"), D("1.5"))
        self.assertEqual(svc.parse_quantity("1.5", label="Q"), D("1.5"))
        self.assertEqual(svc.parse_quantity("2", label="Q"), D("2"))
        for raw in ["0", "-1", "", "uno", "1.2.3"]:
            with self.subTest(raw=raw), self.assertRaises(svc.FieldError):
                svc.parse_quantity(raw, label="Q")

    def test_day_validation(self):
        today = date(2026, 5, 10)
        self.assertEqual(svc.parse_day("", today=today), today)
        self.assertEqual(svc.parse_day("2026-05-01", today=today), date(2026, 5, 1))
        self.assertEqual(svc.parse_day("2026-05-17", today=today), date(2026, 5, 17))
        for raw in ["2026-05-18", "1999-12-31", "2026-02-30", "ayer"]:
            with self.subTest(raw=raw), self.assertRaises(svc.FieldError):
                svc.parse_day(raw, today=today)


class PeriodTests(TestCase):
    today = date(2026, 3, 31)

    def resolve(self, query):
        return svc.resolve_period(QueryDict(query), today=self.today, reference_day=self.today)

    def test_add_months_clamps_day(self):
        self.assertEqual(svc.add_months(date(2026, 3, 31), -1), date(2026, 2, 28))
        self.assertEqual(svc.add_months(date(2024, 3, 31), -1), date(2024, 2, 29))
        self.assertEqual(svc.add_months(date(2026, 1, 15), -2), date(2025, 11, 15))

    def test_presets_and_previous(self):
        six = self.resolve("")
        self.assertEqual((six.start, six.end), (date(2025, 10, 1), self.today))
        self.assertEqual((six.previous().start, six.previous().end), (date(2025, 4, 1), date(2025, 9, 30)))
        ytd = self.resolve("rango=ytd")
        self.assertEqual((ytd.previous().start, ytd.previous().end), (date(2025, 1, 1), date(2025, 3, 31)))
        year = self.resolve("rango=12m")
        self.assertEqual(year.start, date(2025, 4, 1))
        self.assertEqual(len(year.month_keys()), 12)

    def test_custom_compares_same_months_previous_year(self):
        period = self.resolve("anio=2025&mes=3&mes=1&mes=99")
        self.assertTrue(period.is_custom)
        self.assertEqual((period.years, period.months), ([2025], [1, 3]))
        previous = period.previous()
        self.assertEqual((previous.years, previous.months), ([2024], [1, 3]))


class MoneyTests(TestCase):
    def test_uses_rate_of_the_day_or_latest_before(self):
        money = svc.Money("USD", [(date(2026, 1, 1), D("1000")), (date(2026, 1, 10), D("1250"))])
        self.assertEqual(money(D("10000"), date(2026, 1, 5)), D("10"))
        self.assertEqual(money(D("10000"), date(2026, 1, 10)), D("8"))
        self.assertEqual(money(D("10000"), date(2025, 12, 1)), D("10"))  # antes de la primera cotizacion
        self.assertEqual(money.symbol, "US$")

    def test_falls_back_to_pesos_without_rates(self):
        money = svc.Money("USD", [])
        self.assertEqual(money.currency, "ARS")
        self.assertTrue(money.missing_rates)
        self.assertEqual(money(D("500"), date(2026, 1, 1)), D("500"))


class PymeFixtureMixin:
    def setUp(self):
        self.business = PymeBusiness.objects.create(
            slug="test-a", name="Negocio A", unit_singular="docena", unit_plural="docenas", unit_short="doc.",
        )
        self.other = PymeBusiness.objects.create(slug="test-b", name="Negocio B")
        self.user = User.objects.create_user("ana", password="clave-segura-1")
        self.outsider = User.objects.create_user("beto", password="clave-segura-2")
        self.business.members.add(self.user)
        self.other.members.add(self.outsider)
        self.arabes = PymeProduct.objects.create(business=self.business, code="1", name="Arabes")
        self.envio = PymeProduct.objects.create(business=self.business, code="11", name="envio", counts_as_unit=False)
        self.carne = PymeCostCategory.objects.create(business=self.business, name="CARNE")
        self.sueldos = PymeCostCategory.objects.create(business=self.business, name="SUELDOS", cost_type=PymeCostCategory.FIXED)
        self.url = reverse("pyme_erp", kwargs={"slug": self.business.slug})
        self.today = timezone.localdate()

    def login(self, user=None):
        self.client.force_login(user or self.user)

    def sale(self, client_name="Maxi", quantity="2", price="10000", paid=True, product=None, day=None):
        client, _ = PymeClient.objects.get_or_create(business=self.business, name=client_name)
        return PymeSale.objects.create(
            business=self.business, client=client, product=product or self.arabes,
            quantity=D(quantity), unit_price=D(price), paid=paid, date=day or self.today,
        )


class SummaryTests(PymeFixtureMixin, TestCase):
    def test_envio_not_counted_as_units_and_fixed_vs_variable(self):
        self.sale(quantity="10", price="10000")
        self.sale(quantity="1", price="3000", product=self.envio)
        PymeCost.objects.create(business=self.business, category=self.carne, item="MOLIDA", amount=D("40000"), date=self.today)
        PymeCost.objects.create(business=self.business, category=self.sueldos, item="EMPLEADO", amount=D("30000"), date=self.today)
        period = svc.resolve_period(QueryDict(""), today=self.today, reference_day=self.today)
        totals = svc.summarize(*svc.load_period_rows(self.business, period), svc.Money())

        self.assertEqual(totals["sales"], D("103000"))
        self.assertEqual(totals["units"], D("10"))
        self.assertEqual(totals["avg_price_per_unit"], D("10000"))
        self.assertEqual(totals["variable_costs"], D("40000"))
        self.assertEqual(totals["fixed_costs"], D("30000"))
        self.assertEqual(totals["variable_cost_per_unit"], D("4000"))
        self.assertEqual(totals["contribution"], D("63000"))
        self.assertEqual(totals["result"], D("33000"))
        self.assertEqual(totals["break_even_units"], D("5"))  # 30000 / (10000 - 4000)

    def test_comparison_marks_cost_increase_as_bad(self):
        current = {k: D("0") for k in ["sales", "costs", "result", "units", "contribution", "avg_price_per_unit"]}
        previous = dict(current)
        current.update(sales=D("120"), costs=D("110"))
        previous.update(sales=D("100"), costs=D("100"))
        rows = svc.comparison(current, previous)
        self.assertEqual(rows["sales"]["change"], D("20"))
        self.assertTrue(rows["sales"]["good"])
        self.assertFalse(rows["costs"]["good"])
        self.assertIsNone(rows["result"]["change"])


class ReceivablesTests(PymeFixtureMixin, TestCase):
    def test_payments_cancel_oldest_debt_first(self):
        today = date(2026, 6, 30)
        self.sale("Bar", quantity="1", price="1000", paid=False, day=today - timedelta(days=90))
        self.sale("Bar", quantity="1", price="2000", paid=False, day=today - timedelta(days=45))
        self.sale("Bar", quantity="1", price="4000", paid=False, day=today - timedelta(days=5))
        self.sale("Bar", quantity="1", price="9999", paid=True, day=today)
        bar = PymeClient.objects.get(business=self.business, name="Bar")
        PymePayment.objects.create(business=self.business, client=bar, amount=D("1500"), date=today)

        rows, totals = svc.receivables(self.business, today)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["balance"], D("5500"))
        self.assertEqual(rows[0]["buckets"], {"0-30": D("4000"), "31-60": D("1500"), "+60": D("0")})
        self.assertEqual(rows[0]["oldest_days"], 45)
        self.assertEqual(totals["balance"], D("5500"))

    def test_overpayment_shows_credit(self):
        self.sale("Bar", quantity="1", price="1000", paid=False)
        PymePayment.objects.create(business=self.business, client=PymeClient.objects.get(name="Bar"), amount=D("1500"))
        rows, _ = svc.receivables(self.business, self.today)
        self.assertEqual(rows[0]["balance"], D("-500"))


class AccessTests(PymeFixtureMixin, TestCase):
    def test_anonymous_sees_login_and_cannot_post(self):
        response = self.client.get(self.url)
        self.assertContains(response, 'value="login"')
        self.client.post(self.url, {"action": "sale", "client": "X", "quantity": "1", "unit_price": "1", "product_id": self.arabes.id})
        self.assertFalse(PymeSale.objects.filter(business=self.business).exists())

    def test_member_login_and_outsider_rejected(self):
        bad = self.client.post(self.url, {"action": "login", "username": "beto", "password": "clave-segura-2"})
        self.assertContains(bad, "Usuario o contrasena incorrectos")
        ok = self.client.post(self.url, {"action": "login", "username": "ANA", "password": "clave-segura-1"})
        self.assertRedirects(ok, self.url, fetch_redirect_response=False)
        self.assertContains(self.client.get(self.url), "Carga diaria")

    def test_superuser_can_enter_any_business(self):
        admin = User.objects.create_superuser("root", password="x-very-secret")
        self.login(admin)
        self.assertContains(self.client.get(self.url), "Carga diaria")

    def test_cannot_touch_other_business_records(self):
        other_client = PymeClient.objects.create(business=self.other, name="Ajeno")
        foreign = PymeSale.objects.create(business=self.other, client=other_client, quantity=1, unit_price=5)
        self.login()
        response = self.client.post(self.url, {"action": "sale_delete", "sale_id": foreign.id})
        self.assertEqual(response.status_code, 404)
        foreign.refresh_from_db()
        self.assertIsNone(foreign.deleted_at)

    def test_wallet_requires_membership_and_is_per_business(self):
        PersonalWalletMovement.objects.create(business=self.other, amount=D("999"), description="gasto de B")
        wallet_url = reverse("pyme_wallet", kwargs={"slug": self.business.slug})
        self.assertEqual(self.client.get(wallet_url).status_code, 302)
        self.login()
        response = self.client.get(wallet_url + "?tab=historial")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "gasto de B")


class SaleFlowTests(PymeFixtureMixin, TestCase):
    def post(self, **data):
        return self.client.post(self.url, data, follow=True)

    def test_client_names_are_case_insensitive(self):
        self.login()
        self.post(action="sale", client="maxi ", product_id=self.arabes.id, quantity="1,5", unit_price="12.000", paid="on")
        self.post(action="sale", client="MAXI", product_id=self.arabes.id, quantity="2", unit_price="12000")
        self.assertEqual(self.business.clients.count(), 1)
        sales = PymeSale.objects.filter(business=self.business).order_by("id")
        self.assertEqual([s.total for s in sales], [D("18000"), D("24000")])
        self.assertTrue(sales[0].paid)
        self.assertFalse(sales[1].paid)

    def test_invalid_sale_is_rejected_without_side_effects(self):
        self.login()
        response = self.post(action="sale", client="Nuevo", product_id=self.arabes.id, quantity="-3", unit_price="100")
        self.assertContains(response, "no puede ser negativo")
        self.assertFalse(PymeSale.objects.exists())
        self.assertFalse(PymeClient.objects.filter(name="Nuevo").exists())  # la transaccion se revierte

    def test_price_falls_back_to_client_price(self):
        PymeClient.objects.create(business=self.business, name="Club", current_price=D("9500"))
        self.login()
        self.post(action="sale", client="club", product_id=self.arabes.id, quantity="2", unit_price="")
        self.assertEqual(PymeSale.objects.get().unit_price, D("9500"))

    def test_soft_delete_restore_and_audit(self):
        sale = self.sale()
        self.login()
        self.post(action="sale_delete", sale_id=sale.id)
        self.assertFalse(PymeSale.objects.filter(pk=sale.pk).exists())
        self.assertTrue(PymeSale.all_objects.filter(pk=sale.pk, deleted_at__isnull=False).exists())
        page = self.client.get(self.url)
        self.assertContains(page, "Papelera")
        self.post(action="restore", kind="sale", object_id=sale.id)
        self.assertTrue(PymeSale.objects.filter(pk=sale.pk).exists())
        actions = list(PymeAuditLog.objects.filter(object_id=sale.id, model_name="PymeSale").values_list("action", flat=True))
        self.assertEqual(sorted(actions), ["delete", "restore"])
        self.assertEqual(PymeAuditLog.objects.filter(action="delete").first().user, self.user)

    def test_payment_reduces_balance(self):
        self.sale("Bar", quantity="1", price="5000", paid=False)
        self.login()
        self.post(action="payment", client="bar", amount="2.000", method="transferencia")
        rows, _ = svc.receivables(self.business, self.today)
        self.assertEqual(rows[0]["balance"], D("3000"))
        response = self.post(action="payment", client="Desconocido", amount="10")
        self.assertContains(response, "no existe")

    def test_metrics_page_query_count_does_not_grow_with_clients(self):
        self.login()
        for index in range(3):
            self.sale(f"Cliente {index}")
        with CaptureQueriesContext(connection) as few:
            self.client.get(self.url + "?tab=metricas")
        for index in range(3, 40):
            self.sale(f"Cliente {index}")
        with CaptureQueriesContext(connection) as many:
            self.client.get(self.url + "?tab=metricas")
        self.assertEqual(len(few.captured_queries), len(many.captured_queries))

    def test_get_does_not_write(self):
        self.login()
        self.client.get(self.url)
        with CaptureQueriesContext(connection) as queries:
            self.client.get(self.url + "?tab=metricas&rango=12m")
        writes = [q["sql"] for q in queries.captured_queries if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]
        # La sesion puede guardarse; las tablas del ERP no.
        self.assertFalse([sql for sql in writes if "pyme" in sql.lower()])


class StockTests(PymeFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.harina = PymeSupply.objects.create(business=self.business, name="Harina", unit="kg", min_stock=D("10"))
        self.login()

    def level(self):
        return next(row for row in svc.supply_levels(self.business) if row["supply"] == self.harina)

    def test_purchase_from_cost_consumption_and_count(self):
        self.client.post(self.url, {
            "action": "cost", "category_id": self.carne.id, "item": "HARINA", "amount": "50.000",
            "supply_id": self.harina.id, "supply_quantity": "25",
        })
        cost = PymeCost.objects.get()
        self.assertEqual(self.level()["stock"], D("25"))
        self.assertEqual(self.level()["unit_cost"], D("2000"))

        self.client.post(self.url, {"action": "stock", "supply_id": self.harina.id, "kind": "out", "quantity": "18"})
        row = self.level()
        self.assertEqual(row["stock"], D("7"))
        self.assertTrue(row["low"])

        self.client.post(self.url, {"action": "stock", "supply_id": self.harina.id, "kind": "count", "quantity": "5,5"})
        self.assertEqual(self.level()["stock"], D("5.5"))
        self.assertEqual(PymeStockMovement.objects.filter(kind="adjust").get().quantity, D("-1.5"))

        self.client.post(self.url, {"action": "cost_delete", "cost_id": cost.id})
        self.assertEqual(self.level()["stock"], D("-19.5"))
        self.client.post(self.url, {"action": "restore", "kind": "cost", "object_id": cost.id})
        self.assertEqual(self.level()["stock"], D("5.5"))

    def test_cost_edit_updates_linked_stock(self):
        self.client.post(self.url, {
            "action": "cost", "category_id": self.carne.id, "item": "HARINA", "amount": "1000",
            "supply_id": self.harina.id, "supply_quantity": "10",
        })
        cost = PymeCost.objects.get()
        self.client.post(self.url, {
            "action": "cost_update", "cost_id": cost.id, "category_id": self.carne.id, "item": "HARINA",
            "amount": "1000", "supply_id": self.harina.id, "supply_quantity": "12",
        })
        self.assertEqual(self.level()["stock"], D("12"))
        self.client.post(self.url, {
            "action": "cost_update", "cost_id": cost.id, "category_id": self.carne.id, "item": "HARINA", "amount": "1000",
        })
        self.assertEqual(self.level()["stock"], D("0"))


class LegacyUrlsTests(TestCase):
    def test_seeded_businesses_keep_old_urls(self):
        self.assertTrue(PymeBusiness.objects.filter(slug="naif", unit_plural="docenas").exists())
        self.assertTrue(PymeBusiness.objects.filter(slug="rodriguez").exists())
        for name in ["pymes_naif", "naif_wallet", "distribuidora_rodriguez", "rodriguez_wallet"]:
            with self.subTest(name=name):
                self.assertIn(self.client.get(reverse(name), HTTP_HOST="localhost").status_code, (200, 302))


class BrandOnboardingTests(PymeFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.brand_url = reverse("pyme_brand", kwargs={"slug": self.business.slug})

    def test_new_business_is_sent_to_wizard_and_outsider_cannot_enter(self):
        self.business.onboarding_done = False
        self.business.save()
        self.login()
        self.assertRedirects(self.client.get(self.url), self.brand_url, fetch_redirect_response=False)
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(self.brand_url).status_code, 302)
        self.client.post(self.brand_url, {"action": "productos", "pick": ["Pollo entero"]})
        self.assertFalse(self.business.products.filter(name="Pollo entero").exists())

    def test_brand_saves_colors_and_validates_logo(self):
        self.login()
        colors = {"color_primary": "#C4561A", "color_primary_dark": "#3e2417", "color_accent": "#f2b36b", "color_accent_soft": "#f7ead6"}
        self.client.post(self.brand_url, {"action": "marca", "logo_data": "data:image/png;base64,iVBORw0KGgo=", **colors})
        self.business.refresh_from_db()
        self.assertEqual(self.business.color_primary, "#c4561a")
        self.assertTrue(self.business.logo_src.startswith("data:image/png"))
        self.client.post(self.brand_url, {"action": "marca", "logo_data": "javascript:alert(1)", **colors})
        self.business.refresh_from_db()
        self.assertTrue(self.business.logo_data.startswith("data:image/png"))
        self.client.post(self.brand_url, {"action": "marca", **colors, "color_accent": "red"})
        self.business.refresh_from_db()
        self.assertEqual(self.business.color_accent, "#f2b36b")

    def test_products_step_activates_creates_and_deactivates(self):
        self.login()
        self.client.post(self.brand_url, {"action": "productos", "pick": ["Milanesas de pollo", "Maple de huevos x30"], "custom": "Combo semanal\n"})
        names = set(self.business.products.filter(active=True).values_list("name", flat=True))
        self.assertEqual(names, {"Milanesas de pollo", "Maple de huevos x30", "Combo semanal", "envio"})
        self.assertEqual(self.business.products.get(name="Milanesas de pollo").sale_unit, "kg")
        self.arabes.refresh_from_db()
        self.assertFalse(self.arabes.active)  # destildado: se desactiva, no se borra

    def test_prices_step_finishes_onboarding(self):
        self.business.onboarding_done = False
        self.business.save()
        self.login()
        response = self.client.post(self.brand_url, {
            "action": "precios", f"p{self.arabes.id}_unit": "kg",
            f"p{self.arabes.id}_retail": "12.000", f"p{self.arabes.id}_wholesale": "10000",
        })
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        self.arabes.refresh_from_db()
        self.business.refresh_from_db()
        self.assertEqual((self.arabes.sale_unit, self.arabes.suggested_price, self.arabes.wholesale_price), ("kg", D("12000"), D("10000")))
        self.assertTrue(self.business.onboarding_done)


class PriceListTests(PymeFixtureMixin, TestCase):
    def test_sale_without_price_uses_client_price_list(self):
        self.arabes.suggested_price = D("12000")
        self.arabes.wholesale_price = D("9000")
        self.arabes.save()
        PymeClient.objects.create(business=self.business, name="Almacen", price_list=PymeClient.WHOLESALE)
        self.login()
        self.client.post(self.url, {"action": "sale", "client": "Almacen", "product_id": self.arabes.id, "quantity": "2"})
        self.client.post(self.url, {"action": "sale", "client": "Vecina", "product_id": self.arabes.id, "quantity": "1"})
        prices = dict(self.business.sales.values_list("client__name", "unit_price"))
        self.assertEqual(prices, {"Almacen": D("9000"), "Vecina": D("12000")})
