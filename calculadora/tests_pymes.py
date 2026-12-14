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
    PymeCostItem,
    PymePayment,
    PymeAnnouncement,
    PymeOrder,
    PymeOrderPayment,
    PymeProduct,
    PymeProductAdjustment,
    PymeProduction,
    PymeRecipeLine,
    PymeSale,
    PymeSupplierPayment,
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
        month = self.resolve("")  # por defecto: mes en curso
        self.assertEqual((month.key, month.start, month.end), ("mes", date(2026, 3, 1), self.today))
        self.assertEqual((month.previous().start, month.previous().end), (date(2026, 2, 1), date(2026, 2, 28)))
        six = self.resolve("rango=6m")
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
        self.assertContains(bad, "Usuario o contraseña incorrectos")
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


class OrderTests(PymeFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.maple = PymeProduct.objects.create(business=self.business, code="m", name="Maple", suggested_price=D("6000"), wholesale_price=D("5000"))
        self.login()

    def order(self, **extra):
        data = {
            "action": "order", "client": "Almacen", "date": self.today.isoformat(), "paid": "on",
            "line_product": [self.arabes.id, self.maple.id, self.arabes.id],
            "line_qty": ["1,5", "2", ""],  # la tercera fila vacia se ignora
            "line_price": ["10000", "", ""],
        }
        data.update(extra)
        return self.client.post(self.url, data)

    def test_order_creates_numbered_lines_and_uses_price_list(self):
        PymeClient.objects.create(business=self.business, name="Almacen", price_list=PymeClient.WHOLESALE)
        response = self.order()
        order = PymeOrder.objects.get(business=self.business)
        self.assertEqual(order.number, 1)
        self.assertIn(f"pedido={order.id}", response["Location"])
        lines = {line.product.name: (line.quantity, line.unit_price, line.total) for line in order.lines.all()}
        self.assertEqual(lines, {"Arabes": (D("1.5"), D("10000"), D("15000")), "Maple": (D("2"), D("5000"), D("10000"))})
        self.order()
        self.assertEqual(sorted(PymeOrder.objects.values_list("number", flat=True)), [1, 2])
        # numeracion independiente por negocio
        other_client = PymeClient.objects.create(business=self.other, name="X")
        self.assertEqual(PymeOrder.objects.filter(business=self.other).count(), 0)
        self.assertTrue(other_client)

    def test_order_without_lines_is_rejected(self):
        self.order(line_qty=["", "", ""])
        self.assertFalse(PymeOrder.objects.exists())
        self.assertFalse(PymeSale.objects.exists())

    def test_order_delete_sends_lines_to_trash_and_number_is_not_reused(self):
        self.order()
        order = PymeOrder.objects.get()
        self.client.post(self.url, {"action": "order_delete", "order_id": order.id})
        self.assertFalse(PymeSale.objects.filter(order=order).exists())
        self.assertEqual(PymeSale.all_objects.filter(order=order).count(), 2)
        self.order()
        self.assertEqual(PymeOrder.objects.get().number, 2)

    def test_receipt_page_and_access(self):
        client = PymeClient.objects.create(business=self.business, name="Juana Perez", phone="5493516123456")
        self.order(client="Juana Perez")
        order = PymeOrder.objects.get()
        url = reverse("pyme_order", kwargs={"slug": self.business.slug, "order_id": order.id})
        response = self.client.get(url)
        self.assertContains(response, "N° 00001")
        self.assertContains(response, "$ 27.000")  # 15000 + 2 x 6000 (minorista)
        self.assertContains(response, "https://wa.me/5493516123456?text=%C2%A1Hola%20Juana")
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(url).status_code, 302)
        self.assertTrue(client)


class WhatsAppTests(PymeFixtureMixin, TestCase):
    def test_normalize_phone_variants(self):
        for raw in ("351 6123456", "0351 15 612-3456", "+54 9 351 612 3456", "351156123456", "54 351 6123456"):
            self.assertEqual(svc.normalize_phone(raw), "5493516123456", raw)
        self.assertEqual(svc.normalize_phone("11 2345 6789"), "5491123456789")
        self.assertEqual(svc.normalize_phone(""), "")
        with self.assertRaises(svc.FieldError):
            svc.normalize_phone("123")

    def test_client_phone_and_collection_link(self):
        self.business.wa_payment_info = "Alias: negocio.mp"
        self.business.save()
        self.login()
        self.client.post(self.url, {"action": "client", "client_name": "Maxi", "phone": "0351 15 6123456"})
        client = PymeClient.objects.get(business=self.business, name="Maxi")
        self.assertEqual(client.phone, "5493516123456")
        self.sale(client_name="Maxi", quantity="1", price="8000", paid=False)
        response = self.client.get(self.url + "?tab=cuenta")
        self.assertContains(response, "https://wa.me/5493516123456?text=")
        self.assertContains(response, "%24%208.000")  # "$ 8.000" en el mensaje
        self.assertContains(response, "Alias%3A%20negocio.mp")

    def test_bad_phone_shows_error_and_keeps_old(self):
        client = PymeClient.objects.create(business=self.business, name="Maxi", phone="5493516123456")
        self.login()
        response = self.client.post(self.url, {"action": "client_update", "client_id": client.id, "current_price": "0", "active": "on", "phone": "12"}, follow=True)
        self.assertContains(response, "Teléfono")
        client.refresh_from_db()
        self.assertEqual(client.phone, "5493516123456")


class ResaleTests(PymeFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.mercaderia = PymeCostCategory.objects.create(business=self.business, name="MERCADERIA REVENTA")
        self.pata = PymeProduct.objects.create(business=self.business, code="pm", name="Pata muslo", sale_unit="kg", kind=PymeProduct.RESALE, suggested_price=D("5000"))
        self.login()

    def buy(self, qty, amount, **extra):
        data = {"action": "cost", "date": self.today.isoformat(), "category_id": self.mercaderia.id, "item": "PATA MUSLO",
                "amount": amount, "paid": "on", "resale_product_id": self.pata.id, "resale_quantity": qty}
        data.update(extra)
        return self.client.post(self.url, data)

    def row(self):
        period = svc.resolve_period(QueryDict(""), today=self.today, reference_day=self.today)
        return next(r for r in svc.product_margins(self.business, period, self.today) if r["product"].id == self.pata.id)

    def test_purchase_sale_and_adjustments_drive_stock_cost_and_margin(self):
        self.buy("20", "60.000")      # 3000/kg
        self.buy("10", "40000")       # 4000/kg -> promedio 100000/30 = 3333,33
        self.sale(product=self.pata, quantity="5", price="5000")
        row = self.row()
        self.assertEqual(row["stock"], D("25"))
        self.assertEqual(round(row["avg_cost"], 2), D("3333.33"))
        self.assertEqual(round(row["unit_margin"], 2), D("1666.67"))
        self.assertEqual(round(row["gross_profit"], 2), D("8333.33"))
        self.client.post(self.url, {"action": "product_adjust", "product_id": self.pata.id, "reason": "merma", "quantity": "1,5"})
        self.assertEqual(self.row()["stock"], D("23.5"))
        self.client.post(self.url, {"action": "product_adjust", "product_id": self.pata.id, "reason": "conteo", "quantity": "22"})
        self.assertEqual(self.row()["stock"], D("22"))
        self.assertEqual(PymeProductAdjustment.objects.count(), 2)

    def test_editing_cost_can_unlink_purchase_and_own_products_have_no_stock(self):
        self.buy("10", "30000")
        cost = PymeCost.objects.get(product=self.pata)
        self.client.post(self.url, {"action": "cost_update", "cost_id": cost.id, "date": self.today.isoformat(),
                                    "category_id": self.mercaderia.id, "item": "PATA MUSLO", "amount": "30000", "resale_product_id": ""})
        cost.refresh_from_db()
        self.assertIsNone(cost.product_id)
        self.assertEqual(self.row()["stock"], D("0"))
        period = svc.resolve_period(QueryDict(""), today=self.today, reference_day=self.today)
        own = next(r for r in svc.product_margins(self.business, period, self.today) if r["product"].id == self.arabes.id)
        self.assertIsNone(own["stock"])

    def test_cannot_link_purchase_to_own_product_and_page_renders(self):
        self.buy("5", "1000", resale_product_id=self.arabes.id)
        self.assertFalse(PymeCost.objects.exists())  # 404 dentro de la transaccion: no se guarda nada
        response = self.client.get(self.url + "?tab=productos")
        self.assertContains(response, "Productos: stock y margen")
        self.assertContains(response, "Compra de producto de reventa")

    def test_wizard_catalog_sets_kind(self):
        brand_url = reverse("pyme_brand", kwargs={"slug": self.business.slug})
        self.client.post(brand_url, {"action": "productos", "pick": ["Pollo entero", "Milanesas de pollo"]})
        kinds = dict(self.business.products.filter(name__in=["Pollo entero", "Milanesas de pollo"]).values_list("name", "kind"))
        self.assertEqual(kinds, {"Pollo entero": "reventa", "Milanesas de pollo": "propia"})


class MetricsChartTests(PymeFixtureMixin, TestCase):
    def test_monthly_chart_data_and_mixed_units_kpis(self):
        self.login()
        self.sale(quantity="2", price="10000")
        response = self.client.get(self.url + "?tab=metricas")
        self.assertContains(response, 'id="monthlyChartData"')
        self.assertContains(response, "Docenas vendidas")  # un solo tipo de unidad: se mantienen los KPIs por unidad
        PymeProduct.objects.create(business=self.business, code="kg1", name="Pechuga", sale_unit="kg")
        response = self.client.get(self.url + "?tab=metricas")
        self.assertContains(response, "Punto de equilibrio")
        self.assertNotContains(response, "Docenas vendidas")
        monthly = response.context["charts"]["monthly_json"]
        self.assertTrue(any(row["sales"] == 20000.0 for row in monthly))


class PurchaseRecipeProductionTests(PymeFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.pechuga = PymeProduct.objects.create(business=self.business, code="pe", name="Pechuga", sale_unit="kg", kind=PymeProduct.RESALE)
        self.mila = PymeProduct.objects.create(business=self.business, code="mi", name="Milanesas", sale_unit="kg", suggested_price=D("9000"))
        self.pan = PymeSupply.objects.create(business=self.business, name="Pan rallado", unit="kg")
        self.huevo = PymeSupply.objects.create(business=self.business, name="Huevo", unit="u")
        self.login()

    def buy(self, item, qty, amount):
        return self.client.post(self.url, {"action": "purchase", "purchase_item": item, "quantity": qty, "amount": amount, "paid": "on"})

    def test_purchase_tab_links_cost_to_product_or_supply(self):
        self.buy(f"p:{self.pechuga.id}", "10", "50.000")
        self.buy(f"s:{self.pan.id}", "5", "10000")
        purchase = PymeCost.objects.get(product=self.pechuga)
        self.assertEqual((purchase.category.name, purchase.product_quantity, purchase.item), ("MERCADERIA REVENTA", D("10"), "PECHUGA"))
        self.assertEqual(svc.current_stock(self.pan), D("5"))
        self.assertEqual(PymeCost.objects.get(stock_movements__supply=self.pan).category.name, "MATERIA PRIMA")
        self.buy(f"p:{self.arabes.id}", "1", "100")  # producto propio: no es compra de reventa
        self.assertEqual(PymeCost.objects.count(), 2)

    def recipe(self):
        recipe_url = reverse("pyme_recipe", kwargs={"slug": self.business.slug, "product_id": self.mila.id})
        return self.client.post(recipe_url, {
            "action": "recipe_save", "recipe_yield": "5", "recipe_extra_cost": "2000",
            "ing_item": [f"p:{self.pechuga.id}", f"s:{self.pan.id}", f"s:{self.huevo.id}", ""],
            "ing_qty": ["4", "1", "6", ""],
        })

    def test_recipe_cost_margin_and_production_consumes_ingredients(self):
        self.buy(f"p:{self.pechuga.id}", "10", "50000")   # 5000/kg
        self.buy(f"s:{self.pan.id}", "5", "10000")        # 2000/kg
        self.buy(f"s:{self.huevo.id}", "30", "9000")      # 300/u
        self.recipe()
        self.mila.refresh_from_db()
        self.assertEqual(self.mila.recipe_lines.count(), 3)
        recipe = svc.recipe_breakdown(self.mila, svc.supply_unit_costs(self.business), svc.product_avg_costs(self.business, self.today))
        # 4*5000 + 1*2000 + 6*300 + 2000 extra = 25800 por tanda de 5 kg -> 5160/kg
        self.assertEqual(recipe["total"], D("25800"))
        self.assertEqual(recipe["unit_cost"], D("5160"))
        self.client.post(self.url, {"action": "production", "product_id": self.mila.id, "quantity": "10"})  # 2 tandas
        production = PymeProduction.objects.get()
        self.assertEqual(production.unit_cost, D("5160.00"))
        self.assertEqual(svc.current_stock(self.pan), D("3"))
        self.assertEqual(svc.current_stock(self.huevo), D("18"))
        self.assertEqual(svc.product_stock(self.pechuga), D("2"))
        self.sale(product=self.mila, quantity="3", price="9000")
        period = svc.resolve_period(QueryDict(""), today=self.today, reference_day=self.today)
        row = next(r for r in svc.product_margins(self.business, period, self.today) if r["product"].id == self.mila.id)
        self.assertEqual((row["stock"], row["avg_cost"], row["unit_margin"]), (D("7"), D("5160"), D("3840")))
        # borrar la produccion devuelve los ingredientes
        self.client.post(self.url, {"action": "production_delete", "production_id": production.id})
        self.assertEqual(svc.current_stock(self.pan), D("5"))
        self.assertEqual(svc.product_stock(self.pechuga), D("10"))

    def test_recipe_page_renders_and_production_requires_recipe(self):
        self.client.post(self.url, {"action": "production", "product_id": self.mila.id, "quantity": "5"})
        self.assertFalse(PymeProduction.objects.exists())
        self.recipe()
        page = self.client.get(reverse("pyme_recipe", kwargs={"slug": self.business.slug, "product_id": self.mila.id}))
        self.assertContains(page, "sin compra")  # todavia no hay compras: costo incompleto
        self.assertContains(page, "Pan rallado")
        erp = self.client.get(self.url)
        self.assertContains(erp, 'data-tab="purchase"')
        self.assertContains(erp, "Guardar producción")
        self.client.force_login(self.outsider)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(self.client.get(reverse("pyme_recipe", kwargs={"slug": self.business.slug, "product_id": self.mila.id})).status_code, 302)


class PlainQtyFilterTests(TestCase):
    def test_plainqty_round_trips_through_parse_quantity(self):
        from calculadora.templatetags.naif_format import plainqty
        for raw in ("1.2", "1500", "0.125", "12.5", "3"):
            text = plainqty(D(raw))
            self.assertEqual(svc.parse_quantity(text, label="x"), D(raw), text)
        self.assertEqual(plainqty(D("1500.000")), "1500")
        self.assertEqual(plainqty(D("1.200")), "1,2")


class DayBookRenderTests(PymeFixtureMixin, TestCase):
    def test_day_with_costs_and_supply_purchase_renders(self):
        """Regresion: el libro del dia con costos (incluye _pymes_cost_actions) no debe fallar, tampoco en dias pasados."""
        self.login()
        yesterday = self.today - timedelta(days=1)
        supply = PymeSupply.objects.create(business=self.business, name="Harina", unit="kg")
        self.client.post(self.url, {"action": "purchase", "date": yesterday.isoformat(), "purchase_item": f"s:{supply.id}", "quantity": "1,2", "amount": "1200", "paid": "on"})
        response = self.client.get(self.url + f"?fecha={yesterday.isoformat()}")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-supply-qty="1,2"')


class ReadOnlyUserTests(PymeFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.viewer = User.objects.create_user("lectora", password="clave-segura-3")
        self.business.readonly_members.add(self.viewer)

    def test_readonly_can_login_and_see_but_not_write(self):
        ok = self.client.post(self.url, {"action": "login", "username": "lectora", "password": "clave-segura-3"})
        self.assertRedirects(ok, self.url, fetch_redirect_response=False)
        page = self.client.get(self.url)
        self.assertContains(page, "Modo solo lectura")
        self.assertContains(page, 'class="readonly"')
        response = self.client.post(self.url, {"action": "order", "client": "X", "line_product": [self.arabes.id], "line_qty": ["1"], "line_price": ["100"]}, follow=True)
        self.assertContains(response, "solo lectura")
        self.assertFalse(PymeSale.objects.exists())
        self.client.post(self.url, {"action": "cost", "category_id": self.carne.id, "item": "X", "amount": "100"})
        self.assertFalse(PymeCost.objects.exists())
        brand_url = reverse("pyme_brand", kwargs={"slug": self.business.slug})
        self.client.post(brand_url, {"action": "productos", "pick": ["Pollo entero"]})
        self.assertFalse(self.business.products.filter(name="Pollo entero").exists())
        recipe_url = reverse("pyme_recipe", kwargs={"slug": self.business.slug, "product_id": self.arabes.id})
        self.assertEqual(self.client.get(recipe_url).status_code, 200)
        self.client.post(recipe_url, {"action": "recipe_save", "recipe_yield": "1"})
        self.arabes.refresh_from_db()
        self.assertEqual(self.arabes.recipe_yield, 0)
        wallet_url = reverse("pyme_wallet", kwargs={"slug": self.business.slug})
        self.assertEqual(self.client.get(wallet_url).status_code, 200)
        before = PersonalWalletMovement.objects.count()
        self.client.post(wallet_url, {"action": "expense", "amount": "100", "description": "x"})
        self.assertEqual(PersonalWalletMovement.objects.count(), before)
        # salir sigue funcionando
        self.client.post(self.url, {"action": "logout"})
        self.assertContains(self.client.get(self.url), 'value="login"')

    def test_members_still_edit_and_readonly_is_per_business(self):
        self.login()
        self.assertNotContains(self.client.get(self.url), "Modo solo lectura")
        self.assertTrue(self.business.user_can_edit(self.user))
        self.assertFalse(self.business.user_can_edit(self.viewer))
        self.assertFalse(self.other.user_can_access(self.viewer))


class PaymentsSuppliersWebTests(PymeFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login()

    def order(self, method, paid=None, qty="2", price="10000"):
        data = {"action": "order", "client": "Maxi", "line_product": [self.arabes.id], "line_qty": [qty], "line_price": [price], "payment_method": method}
        if paid is not None:
            data["amount_paid"] = paid
        return self.client.post(self.url, data)

    def test_sale_payment_full_partial_and_on_account(self):
        self.order("transferencia")                 # paga todo (monto vacio = total)
        self.order("efectivo", paid="5.000")        # paga 5000 de 20000
        self.order("cuenta")                        # no paga
        orders = list(PymeOrder.objects.order_by("number"))
        self.assertEqual([(o.paid, o.payment_method, o.amount_received) for o in orders],
                         [(True, "transferencia", D("20000")), (False, "efectivo", D("5000")), (False, "", D("0"))])
        self.assertEqual(PymePayment.objects.get().amount, D("5000"))
        rows, totals = svc.receivables(self.business, self.today)
        self.assertEqual(totals["balance"], D("35000"))  # 15000 + 20000
        client = PymeClient.objects.get(name="Maxi")
        entries, st = svc.client_statement(self.business, client)
        self.assertEqual((st["bought"], st["paid_in"], st["balance"]), (D("60000"), D("5000"), D("35000")))
        page = self.client.get(reverse("pyme_client", kwargs={"slug": self.business.slug, "client_id": client.id}))
        self.assertContains(page, "Pedido N° 1")
        self.assertContains(page, "Contado")
        self.assertContains(page, "A cuenta")

    def test_purchase_partial_creates_supplier_debt_and_payment_clears_it(self):
        pollo = PymeProduct.objects.create(business=self.business, code="po", name="Pollo", sale_unit="kg", kind=PymeProduct.RESALE)
        base = {"action": "purchase", "purchase_item": f"p:{pollo.id}", "quantity": "10", "amount": "50000", "supplier": "Granja Sur"}
        self.client.post(self.url, {**base, "payment_method": "efectivo", "amount_paid": "20000"})
        self.client.post(self.url, {**base, "supplier": "", "payment_method": "cuenta"})  # sin proveedor: rechazada
        self.assertEqual(PymeCost.objects.count(), 1)
        period = svc.resolve_period(QueryDict(""), today=self.today, reference_day=self.today)
        rows, totals = svc.supplier_rows(self.business, period, self.today)
        granja = next(r for r in rows if r["name"] == "Granja Sur")
        self.assertEqual((granja["debt"], granja["total"]), (D("30000"), D("50000")))
        self.client.post(self.url, {"action": "supplier_payment", "supplier": "granja sur", "amount": "30000", "method": "transferencia"})
        rows, totals = svc.supplier_rows(self.business, period, self.today)
        self.assertEqual(next(r for r in rows if r["key"] == "granja sur")["debt"], D("0"))
        self.assertContains(self.client.get(self.url + "?tab=proveedores"), "Registrar pago a proveedor")

    def test_purge_from_trash_and_adding_adjustments(self):
        sale = self.sale()
        sale.soft_delete(self.user)
        self.client.post(self.url, {"action": "purge", "kind": "sale", "object_id": sale.id})
        self.assertFalse(PymeSale.all_objects.filter(pk=sale.id).exists())
        alive = self.sale()
        self.client.post(self.url, {"action": "purge", "kind": "sale", "object_id": alive.id})  # no esta en la papelera
        self.assertTrue(PymeSale.objects.filter(pk=alive.id).exists())
        pollo = PymeProduct.objects.create(business=self.business, code="po2", name="Pollo2", kind=PymeProduct.RESALE)
        self.client.post(self.url, {"action": "product_adjust", "product_id": pollo.id, "reason": "devolucion", "quantity": "2"})
        self.client.post(self.url, {"action": "product_adjust", "product_id": pollo.id, "reason": "merma", "quantity": "0,5"})
        self.assertEqual(svc.product_stock(pollo), D("1.5"))

    def test_site_is_private_until_published(self):
        site = reverse("pyme_site", kwargs={"slug": self.business.slug})
        self.assertContains(self.client.get(site), "Vista previa")  # miembro: ve la vista previa
        self.client.logout()
        self.assertEqual(self.client.get(site).status_code, 404)
        self.login()
        self.client.post(self.url, {"action": "site_settings", "web_enabled": "on", "web_show_prices": "on", "whatsapp_phone": "351 6123456",
                                    "instagram": "@caseritas", "web_description": "Comidas caseras", "web_delivery_text": "Envios"})
        self.business.refresh_from_db()
        self.assertEqual((self.business.whatsapp_phone, self.business.instagram), ("5493516123456", "caseritas"))
        self.arabes.suggested_price = D("12000")
        self.arabes.save()
        self.client.logout()
        public = self.client.get(site)
        self.assertContains(public, "Comidas caseras")
        self.assertContains(public, "Escribinos por WhatsApp")
        self.assertNotContains(public, "$ 12.000")       # pagina comercial: sin productos ni precios
        self.assertNotContains(public, "wa.me/")          # el boton de WhatsApp todavia no funciona
        self.assertNotContains(public, "Vista previa")

    def test_products_tab_has_filters_sort_and_promo(self):
        response = self.client.get(self.url + "?tab=productos")
        for text in ('id="pfKind"', 'data-sort="num"', "data-promo", 'id="promoModal"', "Editar precios y agregar productos"):
            self.assertContains(response, text)
        self.assertNotContains(response, 'name="kind" onchange')


class MixedPaymentsAnnouncementsClientsTests(PymeFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login()

    def order(self, methods, amounts):
        return self.client.post(self.url, {"action": "order", "client": "Maxi", "line_product": [self.arabes.id], "line_qty": ["2"],
                                           "line_price": ["10000"], "payment_method": methods, "amount_paid": amounts})

    def test_split_payment_full_partial_and_change(self):
        self.order(["efectivo", "transferencia"], ["5000", "15000"])      # 20000 completo con dos medios
        self.order(["efectivo", "transferencia"], ["5000", "3000"])       # 8000 de 20000 -> 12000 a cuenta
        self.order(["efectivo"], ["25000"])                               # paga de mas: vuelto
        o1, o2, o3 = PymeOrder.objects.order_by("number")
        self.assertTrue(o1.paid)
        self.assertEqual(o1.payment_method, "mixto")
        self.assertEqual(sorted(o1.payment_parts.values_list("method", "amount")), [("efectivo", D("5000")), ("transferencia", D("15000"))])
        self.assertFalse(o2.paid)
        self.assertEqual(sorted(PymePayment.objects.values_list("method", "amount")), [("efectivo", D("5000")), ("transferencia", D("3000"))])
        self.assertTrue(o3.paid)
        rows, totals = svc.receivables(self.business, self.today)
        self.assertEqual(totals["balance"], D("12000"))
        client = PymeClient.objects.get(name="Maxi")
        entries, _ = svc.client_statement(self.business, client)
        labels = [e.get("method") for e in entries if e["kind"] == "sale"]
        self.assertIn("Efectivo + Transferencia", labels)

    def test_announcement_shows_once_per_user(self):
        news = PymeAnnouncement.objects.create(business=self.business, title="Novedades", body="Ventas: varios medios de pago\nOtra linea")
        PymeAnnouncement.objects.create(business=self.other, title="De otro negocio", body="x")
        page = self.client.get(self.url)
        self.assertContains(page, "Novedades")
        self.assertContains(page, "<b>Ventas:</b>")
        self.assertNotContains(page, "De otro negocio")
        self.client.post(self.url, {"action": "announcement_seen", "announcement_id": news.id})
        self.assertNotContains(self.client.get(self.url), 'id="newsModal"')
        self.client.force_login(self.outsider)
        self.business.readonly_members.add(self.outsider)  # tambien lo ve y lo puede cerrar un usuario de solo lectura
        self.assertContains(self.client.get(self.url), 'id="newsModal"')
        self.client.post(self.url, {"action": "announcement_seen", "announcement_id": news.id})
        self.assertTrue(news.seen_by.filter(pk=self.outsider.pk).exists())

    def test_clients_table_contact_button_and_mixed_units_columns(self):
        PymeClient.objects.create(business=self.business, name="Maxi", phone="5493516123456")
        self.sale(client_name="Maxi", quantity="1", price="8000", paid=False)
        page = self.client.get(self.url + "?tab=clientes")
        self.assertContains(page, "data-contact")
        self.assertContains(page, 'data-balance="8000"')
        self.assertContains(page, "Precio especial")  # negocio con una sola unidad (docenas): se mantiene
        PymeProduct.objects.create(business=self.business, code="kgx", name="Pechuga", sale_unit="kg")
        page = self.client.get(self.url + "?tab=clientes")
        self.assertNotContains(page, "Precio especial")
        self.assertNotContains(page, 'title="Ventas menos costo variable de lo que compró">Contribución')


class MonthDefaultSuppliersInlineTests(PymeFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login()

    def test_metrics_default_to_current_month_with_daily_chart(self):
        self.sale(quantity="1", price="5000")
        response = self.client.get(self.url + "?tab=metricas")
        self.assertEqual(response.context["period"].key, "mes")
        charts = response.context["charts"]
        self.assertTrue(charts["chart_by_day"])
        self.assertEqual(len(charts["monthly_json"]), self.today.day)       # un punto por dia hasta hoy
        self.assertEqual(charts["monthly_json"][-1]["sales"], 5000.0)
        self.assertContains(response, "por día")
        six = self.client.get(self.url + "?tab=metricas&rango=6m").context["charts"]
        self.assertFalse(six["chart_by_day"])
        self.assertEqual(len(six["monthly_json"]), 6)
        custom = self.client.get(self.url + f"?tab=metricas&anio={self.today.year}&mes=1").context["charts"]
        self.assertTrue(custom["chart_by_day"])
        self.assertEqual(len(custom["monthly_json"]), 31)                   # mes pasado completo

    def test_supplier_rename_and_balance_adjustment_are_recorded(self):
        PymeCost.objects.create(business=self.business, category=self.carne, item="X", amount=D("10000"), supplier="granja sur", paid=False)
        PymeCost.objects.create(business=self.business, category=self.carne, item="Y", amount=D("5000"), supplier="Granja Sur ", paid=True)
        self.client.post(self.url, {"action": "supplier_rename", "old_name": "Granja Sur", "new_name": "Granja del Sur"})
        self.assertEqual(set(PymeCost.objects.values_list("supplier", flat=True)), {"Granja del Sur"})
        self.assertTrue(PymeAuditLog.objects.filter(model_name="Proveedor", summary__contains="Granja del Sur").exists())
        self.client.post(self.url, {"action": "supplier_balance", "supplier": "Granja del Sur", "new_balance": "4.000"})
        adj = PymeSupplierPayment.objects.get(method="ajuste")
        self.assertEqual(adj.amount, D("6000"))
        self.assertIn("de $ 10.000 a $ 4.000", adj.notes)
        self.client.post(self.url, {"action": "supplier_balance", "supplier": "Granja del Sur", "new_balance": "9000"})
        self.assertEqual(svc.supplier_debt(self.business, "granja del sur"), D("9000"))
        page = self.client.get(self.url + "?tab=proveedores&rango=12m")
        self.assertContains(page, "Últimos pagos y ajustes")
        self.assertContains(page, "a la deuda")
        self.assertContains(page, 'href="?tab=proveedores&rango=mes"')

    def test_client_inline_rename(self):
        client = PymeClient.objects.create(business=self.business, name="Maxi", phone="5493516123456", current_price=D("100"))
        self.client.post(self.url, {"action": "client_update", "client_id": client.id, "current_price": "100", "active": "on", "client_name": "Maximiliano"})
        client.refresh_from_db()
        self.assertEqual((client.name, client.phone, client.current_price, client.active), ("Maximiliano", "5493516123456", D("100"), True))
        self.assertContains(self.client.get(self.url + "?tab=clientes"), 'name="client_name" value="Maximiliano"')


class PurchaseCategoriesAccountingTests(PymeFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.materia = PymeCostCategory.objects.create(business=self.business, name="MATERIA PRIMA")
        self.servicios = PymeCostCategory.objects.create(business=self.business, name="SERVICIOS", cost_type=PymeCostCategory.FIXED)
        self.login()

    def buy(self, item, qty="", amount="1000", **extra):
        data = {"action": "purchase", "purchase_item": item, "quantity": qty, "amount": amount, "payment_method": "efectivo"}
        data.update(extra)
        return self.client.post(self.url, data, follow=True)

    def test_purchase_any_category_item_with_or_without_stock(self):
        self.buy(f"c:{self.servicios.id}:GAS", amount="15000")               # gasto sin stock, sin cantidad
        gas = PymeCost.objects.get(item="GAS")
        self.assertEqual((gas.category, gas.amount), (self.servicios, D("15000")))
        self.assertFalse(PymeSupply.objects.filter(name__iexact="gas").exists())
        self.buy(f"c:{self.materia.id}:PAN RALLADO", qty="5", amount="10000", track_stock="on", unit="kg")
        pan = PymeSupply.objects.get(business=self.business, name__iexact="pan rallado")
        self.assertEqual((pan.unit, svc.current_stock(pan)), ("kg", D("5")))
        self.assertEqual(PymeCost.objects.get(item="PAN RALLADO").category, self.materia)
        self.buy(f"c:{self.materia.id}:PAN RALLADO", qty="2", amount="4000", track_stock="on", unit="u")  # reusa el insumo
        self.assertEqual(PymeSupply.objects.filter(name__iexact="pan rallado").count(), 1)
        self.assertEqual(svc.current_stock(pan), D("7"))
        response = self.buy(f"c:{self.materia.id}:__new__", qty="10", amount="3000", new_item="Bandejas", track_stock="on", unit="u")
        self.assertContains(response, "Sumó al stock de insumos")
        self.assertTrue(PymeCostItem.objects.filter(category=self.materia, name="BANDEJAS").exists())
        self.buy(f"c:{self.materia.id}:__new__", qty="1", amount="100", new_item="")
        self.assertEqual(PymeCost.objects.count(), 4)                          # sin nombre: rechazada
        page = self.client.get(self.url)
        self.assertContains(page, f'value="c:{self.servicios.id}:__new__"')

    def test_accounting_excel_has_all_sheets_and_totals(self):
        from io import BytesIO
        from openpyxl import load_workbook
        self.sale(quantity="2", price="10000")
        self.sale(client_name="Ana", quantity="1", price="5000", paid=False)
        PymeCost.objects.create(business=self.business, category=self.servicios, item="LUZ", amount=D("7000"), supplier="EPEC")
        url = reverse("pyme_accounting", kwargs={"slug": self.business.slug})
        response = self.client.get(url, {"desde": self.today.replace(day=1).isoformat(), "hasta": self.today.isoformat()})
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment;", response["Content-Disposition"])
        wb = load_workbook(BytesIO(response.content))
        self.assertEqual(wb.sheetnames, ["Resumen", "Ventas", "Compras y gastos", "Cobros", "Pagos a proveedores"])
        ventas = wb["Ventas"]
        self.assertEqual(ventas.max_row, 4)                                   # encabezado + 2 ventas + total
        self.assertEqual(ventas.cell(row=4, column=8).value, "=SUM(H2:H3)")
        self.assertEqual({ventas.cell(row=r, column=9).value for r in (2, 3)}, {"Cobrado", "A cuenta"})
        gastos = wb["Compras y gastos"]
        self.assertEqual((gastos.cell(row=2, column=2).value, gastos.cell(row=2, column=3).value, gastos.cell(row=2, column=8).value), ("SERVICIOS", "Fijo", 7000.0))
        self.assertIn("Contadora" if False else "contadora", response["Content-Disposition"])

    def test_accounting_excel_access(self):
        url = reverse("pyme_accounting", kwargs={"slug": self.business.slug})
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(url).status_code, 302)
        self.business.readonly_members.add(self.outsider)
        self.assertEqual(self.client.get(url).status_code, 200)               # solo lectura tambien descarga
        self.login()
        self.assertContains(self.client.get(self.url + "?tab=contadora"), "Descargar Excel")
