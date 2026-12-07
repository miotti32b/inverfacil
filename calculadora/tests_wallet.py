import json
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from calculadora import pymes_assistant
from calculadora import wallet_services as wsvc
from calculadora.models import (
    BlueDollarRate,
    PersonalAccount,
    PersonalBudget,
    PersonalGoal,
    PersonalRecurring,
    PersonalTransfer,
    PersonalWalletMovement,
    PymeBusiness,
    PymeClient,
    PymeCost,
    PymeCostCategory,
    PymeProduct,
    PymeSale,
)

D = Decimal


class WalletBase(TestCase):
    def setUp(self):
        self.business = PymeBusiness.objects.create(slug="w-test", name="Negocio W", unit_plural="docenas", unit_short="doc.")
        self.user = User.objects.create_user("dueno", password="x-secreta-1")
        self.business.members.add(self.user)
        self.client.force_login(self.user)
        self.url = reverse("pyme_wallet", kwargs={"slug": self.business.slug})
        self.today = timezone.localdate()
        self.settings = wsvc.ensure_setup(self.business)
        self.cash = self.business.wallet_accounts.get(name="Efectivo")
        self.bank = PersonalAccount.objects.create(business=self.business, name="Banco", kind="bank")
        self.card = PersonalAccount.objects.create(business=self.business, name="Visa", kind="card", due_day=self.today.day)
        self.food = self.business.wallet_categories.get(name="Alimentacion")

    def post(self, **data):
        return self.client.post(self.url, data, follow=True)

    def balance(self, account):
        account.refresh_from_db()
        return wsvc.account_balance(account, self.today)


class SetupTests(WalletBase):
    def test_setup_creates_defaults_once(self):
        self.assertTrue(self.business.wallet_categories.filter(kind="income", name="Retiro del negocio").exists())
        count = self.business.wallet_categories.count()
        wsvc.ensure_setup(self.business)
        self.assertEqual(self.business.wallet_categories.count(), count)

    def test_wallet_is_private_per_business(self):
        other = PymeBusiness.objects.create(slug="otro", name="Otro")
        other_account = PersonalAccount.objects.create(business=other, name="Ajena")
        response = self.client.post(self.url, {"action": "expense", "amount": "10", "account_id": other_account.id})
        self.assertEqual(response.status_code, 404)
        outsider = User.objects.create_user("x", password="x-secreta-2")
        self.client.force_login(outsider)
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def test_all_tabs_render(self):
        for tab in ["inicio", "asistente", "movimientos", "metas", "presupuesto", "evolucion", "config"]:
            with self.subTest(tab=tab):
                self.assertEqual(self.client.get(self.url + f"?tab={tab}").status_code, 200)


class AccountsTests(WalletBase):
    def test_balances_with_movements_transfers_and_correction(self):
        self.post(action="income", amount="100.000", account_id=self.bank.id)
        self.post(action="expense", amount="30000", account_id=self.bank.id, category_id=self.food.id)
        self.post(action="transfer", from_account_id=self.bank.id, to_account_id=self.cash.id, amount_from="20000")
        self.assertEqual(self.balance(self.bank), D("50000"))
        self.assertEqual(self.balance(self.cash), D("20000"))
        self.post(action="account_set_balance", account_id=self.bank.id, balance="45000")
        self.assertEqual(self.balance(self.bank), D("45000"))

    def test_buying_dollars_needs_both_amounts_and_tracks_rate(self):
        usd = PersonalAccount.objects.create(business=self.business, name="Dolares", kind="usd")
        response = self.post(action="transfer", from_account_id=self.bank.id, to_account_id=usd.id, amount_from="150000")
        self.assertContains(response, "es obligatorio")
        self.post(action="transfer", from_account_id=self.bank.id, to_account_id=usd.id, amount_from="150000", amount_to="100")
        transfer = PersonalTransfer.objects.get()
        self.assertEqual(transfer.rate, D("1500"))
        self.assertEqual(self.balance(usd), D("100"))

    def test_card_debt_and_installments(self):
        self.post(action="installments", description="Heladera", total_amount="1000", installments="3",
                  account_id=self.card.id, category_id=self.food.id, first_date=self.today.isoformat())
        amounts = list(PersonalWalletMovement.objects.order_by("date").values_list("amount", flat=True))
        self.assertEqual(amounts, [D("333.33"), D("333.33"), D("333.34")])
        rows, totals = wsvc.account_balances(self.business, self.today, wsvc.WalletMoney())
        card = next(r for r in rows if r["account"] == self.card)
        self.assertEqual(card["balance"], D("-333.33"))
        self.assertEqual(card["future"], D("-666.67"))
        alerts = wsvc.card_due_alerts(rows, self.today)
        self.assertEqual(alerts[0]["debt"], D("333.33"))


class WithdrawalTests(WalletBase):
    def test_suggestion_subtracts_withdrawn_and_cushion(self):
        client = PymeClient.objects.create(business=self.business, name="C")
        category = PymeCostCategory.objects.create(business=self.business, name="CARNE")
        month = self.today.replace(day=1)
        PymeSale.objects.create(business=self.business, client=client, quantity=1, unit_price=D("1000000"), date=month)
        PymeCost.objects.create(business=self.business, category=category, item="x", amount=D("200000"), date=month)
        for months_back in (1, 2, 3):  # costos de los 3 meses previos: promedio 300.000
            day = (month - timedelta(days=1)).replace(day=1)
            for _ in range(months_back - 1):
                day = (day - timedelta(days=1)).replace(day=1)
            PymeCost.objects.create(business=self.business, category=category, item="x", amount=D("300000"), date=day)
        self.settings.withdrawals_since = month
        self.settings.save()
        self.post(action="withdrawal", amount="100000", account_id=self.bank.id)
        result = wsvc.withdrawal_suggestion(self.business, self.settings, self.today)
        self.assertEqual(result["profit"], D("800000"))
        self.assertEqual(result["withdrawn"], D("100000"))
        self.assertEqual(result["cushion"], D("300000"))
        self.assertEqual(result["suggested"], D("400000"))
        movement = PersonalWalletMovement.objects.get()
        self.assertEqual(movement.source, "withdrawal")
        self.assertEqual(movement.category.name, "Retiro del negocio")


class GoalsBudgetsRecurringTests(WalletBase):
    def test_goal_contributions_and_achievement(self):
        self.post(action="goal", name="Vacaciones", target_amount="1000", currency="USD")
        goal = PersonalGoal.objects.get()
        self.post(action="goal_contribution", goal_id=goal.id, amount="700")
        self.post(action="goal_contribution", goal_id=goal.id, amount="100", direction="out")
        status = wsvc.goals_status(self.business, self.today)[0]
        self.assertEqual(status["saved"], D("600"))
        self.assertEqual(status["progress"], 60)
        response = self.post(action="goal_contribution", goal_id=goal.id, amount="400")
        self.assertContains(response, "Llegaste a la meta")
        goal.refresh_from_db()
        self.assertIsNotNone(goal.achieved_at)

    def test_goal_deadline_must_be_future(self):
        response = self.post(action="goal", name="X", target_amount="10", deadline="2001-01-01")
        self.assertContains(response, "fecha futura")

    def test_budget_is_inherited_by_next_months(self):
        PersonalBudget.objects.create(category=self.food, year=2026, month=1, amount=D("50000"))
        rows = wsvc.budget_rows(self.business, 2026, 4, {self.food.id: D("60000")}, wsvc.WalletMoney(), date(2026, 4, 30))
        food = next(r for r in rows if r["category"] == self.food)
        self.assertTrue(food["inherited"])
        self.assertEqual(food["percent"], 120)

    def test_recurring_pending_until_paid(self):
        recurring = PersonalRecurring.objects.create(business=self.business, description="Alquiler", amount=D("400000"), day_of_month=1)
        self.assertEqual(len(wsvc.pending_recurring(self.business, self.today)), 1)
        self.post(action="recurring_pay", recurring_id=recurring.id, amount="410000", account_id=self.bank.id)
        self.assertEqual(wsvc.pending_recurring(self.business, self.today), [])
        self.assertEqual(PersonalWalletMovement.objects.get().amount, D("410000"))


class MovementsTests(WalletBase):
    def test_soft_delete_and_restore(self):
        self.post(action="expense", amount="500", account_id=self.cash.id)
        movement = PersonalWalletMovement.objects.get()
        self.post(action="movement_delete", movement_id=movement.id)
        self.assertFalse(PersonalWalletMovement.objects.exists())
        self.post(action="movement_restore", movement_id=movement.id)
        self.assertTrue(PersonalWalletMovement.objects.exists())

    def test_usd_account_movements_are_converted_for_totals(self):
        usd = PersonalAccount.objects.create(business=self.business, name="Dolares", kind="usd")
        BlueDollarRate.objects.create(date=self.today - timedelta(days=3), buy=990, sell=D("1000"))
        PersonalWalletMovement.objects.create(business=self.business, account=usd, kind="expense", amount=D("50"), date=self.today, category=self.food)
        PersonalWalletMovement.objects.create(business=self.business, account=self.cash, kind="expense", amount=D("20000"), date=self.today, category=self.food)
        money = wsvc.WalletMoney.load("ARS", need_rates=True)
        rows = wsvc.movement_rows(self.business, self.today.replace(day=1), self.today, money)
        totals, bars = wsvc.period_totals(rows, money)
        self.assertEqual(totals["expense"], D("70000"))
        usd_view = wsvc.WalletMoney.load("USD")
        totals_usd, _ = wsvc.period_totals(wsvc.movement_rows(self.business, self.today.replace(day=1), self.today, usd_view), usd_view)
        self.assertEqual(totals_usd["expense"], D("70"))

    def test_daily_chart_bars_are_proportional(self):
        rows = [
            {"movement": SimpleNamespace(kind="expense", date=self.today), "ars": D("100")},
            {"movement": SimpleNamespace(kind="expense", date=self.today - timedelta(days=1)), "ars": D("50")},
        ]
        result = wsvc.daily_rows(rows, wsvc.WalletMoney())
        self.assertEqual([r["percent"] for r in result], [50, 100])


# ============================================================
# Asistente (OpenAI simulado)
# ============================================================


def _tool_call(call_id, name, args):
    return SimpleNamespace(id=call_id, function=SimpleNamespace(name=name, arguments=json.dumps(args)))


def _response(content=None, calls=None):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=calls))])


class FakeOpenAI:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **kwargs):
        self.requests.append(kwargs)
        return self.responses.pop(0)


class AssistantTests(WalletBase):
    def setUp(self):
        super().setUp()
        self.product = PymeProduct.objects.create(business=self.business, code="1", name="Arabes")
        PymeClient.objects.create(business=self.business, name="Maxi", current_price=D("12000"))

    def test_proposals_are_resolved_but_not_saved(self):
        fake = FakeOpenAI([
            _response(calls=[
                _tool_call("c1", "proponer_gasto", {"importe": 12000, "categoria": "transporte", "cuenta": "la tarjeta", "descripcion": "nafta"}),
                _tool_call("c2", "proponer_venta", {"cliente": "maxi", "producto": "arabes", "cantidad": 1.5, "cobrado": False}),
            ]),
            _response(content="Listo, revisa las tarjetas y toca Guardar."),
        ])
        result = pymes_assistant.chat(self.business, "gaste 12 lucas en nafta con la tarjeta y vendi docena y media a maxi fiado", client=fake)
        self.assertEqual(len(result["proposals"]), 2)
        expense, sale = result["proposals"]
        self.assertEqual(expense["values"]["account_id"], self.card.id)
        self.assertEqual(expense["values"]["category_id"], self.business.wallet_categories.get(name="Transporte").id)
        self.assertEqual(sale["target"], "erp")
        self.assertEqual(sale["values"]["client"], "Maxi")
        self.assertEqual(sale["values"]["product_id"], self.product.id)
        self.assertFalse(sale["values"]["paid"])
        self.assertFalse(PersonalWalletMovement.objects.exists())
        self.assertFalse(PymeSale.objects.exists())
        self.assertIn("Maxi", fake.requests[0]["messages"][0]["content"])  # el contexto incluye clientes

    def test_query_tools_feed_results_back(self):
        PersonalWalletMovement.objects.create(business=self.business, account=self.bank, kind="income", amount=D("5000"))
        fake = FakeOpenAI([
            _response(calls=[_tool_call("q1", "ver_saldos", {})]),
            _response(content="Tenes 5.000 en el banco."),
        ])
        result = pymes_assistant.chat(self.business, "cuanto tengo?", client=fake)
        self.assertEqual(result["reply"], "Tenes 5.000 en el banco.")
        tool_message = fake.requests[1]["messages"][-1]
        self.assertEqual(tool_message["role"], "tool")
        data = json.loads(tool_message["content"])
        self.assertEqual(next(c for c in data["cuentas"] if c["cuenta"] == "Banco")["saldo"], 5000.0)

    def test_every_query_tool_runs(self):
        ctx = pymes_assistant.AssistantContext(self.business)
        for tool in pymes_assistant.TOOLS:
            name = tool["function"]["name"]
            if name.startswith("ver_"):
                with self.subTest(tool=name):
                    json.dumps(ctx.run_query(name, {}), default=str)

    def test_endpoint_requires_access_and_handles_missing_key(self):
        api = reverse("pyme_assistant", kwargs={"slug": self.business.slug})
        with patch.dict("os.environ", {"OPENAI_API_KEY": ""}), patch.object(pymes_assistant.settings, "OPENAI_API_KEY", None, create=True):
            response = self.client.post(api, json.dumps({"message": "hola"}), content_type="application/json")
        self.assertIn("no está configurado", response.json()["reply"])
        self.client.logout()
        response = self.client.post(api, json.dumps({"message": "hola"}), content_type="application/json")
        self.assertEqual(response.status_code, 403)

    def test_saving_erp_proposal_returns_to_wallet(self):
        erp = reverse("pyme_erp", kwargs={"slug": self.business.slug})
        response = self.client.post(erp, {
            "action": "sale", "client": "Maxi", "product_id": self.product.id, "quantity": "1.5", "unit_price": "",
            "date": self.today.isoformat(), "return_url": self.url + "?tab=asistente",
        })
        self.assertRedirects(response, self.url + "?tab=asistente", fetch_redirect_response=False)
        self.assertEqual(PymeSale.objects.get().total, D("18000"))
        evil = self.client.post(erp, {"action": "sale", "client": "Maxi", "product_id": self.product.id, "quantity": "1", "return_url": "https://malo.com/"})
        self.assertFalse(evil["Location"].startswith("https://malo.com"))

    def test_no_credit_error_is_explained(self):
        class NoCredit(Exception):
            code = "insufficient_quota"

        fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: (_ for _ in ()).throw(NoCredit()))))
        with self.assertRaisesMessage(pymes_assistant.AssistantUnavailable, "sin credito"):
            pymes_assistant.chat(self.business, "hola", client=fake)


class FloatingAssistantTests(AssistantTests):
    def test_bubble_is_on_erp_and_wallet(self):
        erp = reverse("pyme_erp", kwargs={"slug": self.business.slug})
        for url in (erp, self.url):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertContains(response, 'id="paBubble"')
                self.assertContains(response, reverse("pyme_assistant", kwargs={"slug": self.business.slug}))

    def test_feedback_is_saved_with_page_and_user(self):
        from calculadora.models import PymeFeedback

        fake = FakeOpenAI([
            _response(calls=[_tool_call("f1", "registrar_sugerencia", {"mensaje": "Poder cargar varias ventas juntas", "tipo": "idea"})]),
            _response(content="Anotado para una proxima actualizacion."),
        ])
        result = pymes_assistant.chat(self.business, "me cuesta cargar ventas una por una", client=fake, user=self.user, page="erp / carga")
        self.assertTrue(result["feedback_saved"])
        feedback = PymeFeedback.objects.get()
        self.assertEqual((feedback.user, feedback.page, feedback.kind, feedback.status), (self.user, "erp / carga", "idea", "new"))
        feedback.status, feedback.planned_for = "planned", date(2027, 1, 15)
        feedback.save()
        listed = pymes_assistant.AssistantContext(self.business).run_query("ver_sugerencias", {})
        self.assertEqual(listed[0]["planificada_para"], "2027-01-15")

    def test_new_erp_proposals_and_navigation(self):
        from calculadora.models import PymeSupply

        PymeSupply.objects.create(business=self.business, name="Harina", unit="kg")
        ctx = pymes_assistant.AssistantContext(self.business, urls={"erp": "/erp/x/", "wallet": "/erp/x/billetera/"})
        payment = ctx.build_proposal("proponer_cobro", {"cliente": "MAXI", "importe": 5000})
        self.assertEqual((payment["values"]["client"], payment["values"]["action"]), ("Maxi", "payment"))
        stock = ctx.build_proposal("proponer_stock", {"insumo": "harina", "tipo": "conteo", "cantidad": 12})
        self.assertEqual(stock["values"]["kind"], "count")
        price = ctx.build_proposal("proponer_precio_cliente", {"cliente": "maxi", "precio": 13000})
        self.assertEqual(price["values"]["action"], "client_update")
        self.assertIsNone(ctx.build_proposal("proponer_precio_cliente", {"cliente": "nadie", "precio": 1}))
        link = ctx.build_proposal("ir_a", {"pantalla": "cuenta_corriente"})
        self.assertEqual(link["values"]["url"], "/erp/x/?tab=cuenta")

    def test_client_price_card_saves_through_erp(self):
        maxi = PymeClient.objects.get(name="Maxi")
        erp = reverse("pyme_erp", kwargs={"slug": self.business.slug})
        self.client.post(erp, {"action": "client_update", "client_id": maxi.id, "client_name": "Maxi",
                               "current_price": "13.500", "active": "on", "return_url": self.url})
        maxi.refresh_from_db()
        self.assertEqual(maxi.current_price, D("13500"))
        self.assertTrue(maxi.active)

    def test_wallet_form_honours_return_url(self):
        erp = reverse("pyme_erp", kwargs={"slug": self.business.slug})
        response = self.client.post(self.url, {"action": "expense", "amount": "100", "account_id": self.cash.id, "return_url": erp + "?tab=metricas"})
        self.assertRedirects(response, erp + "?tab=metricas", fetch_redirect_response=False)


class WalletImprovementsDec2026Tests(WalletBase):
    def test_after_saving_forms_keep_last_used_date(self):
        old_day = self.today - timedelta(days=3)
        response = self.client.post(self.url, {"action": "expense", "amount": "500", "account_id": self.cash.id,
                                               "category_id": self.food.id, "date": old_day.isoformat()})
        self.assertIn(f"fecha={old_day.isoformat()}", response["Location"])
        page = self.client.get(response["Location"])
        self.assertContains(page, f'name="date" value="{old_day.isoformat()}"')
        self.assertContains(self.client.get(self.url), f'name="date" value="{self.today.isoformat()}"')

    def test_income_includes_business_net_profit_without_double_counting_withdrawals(self):
        client = PymeClient.objects.create(business=self.business, name="C")
        category = PymeCostCategory.objects.create(business=self.business, name="CARNE")
        PymeSale.objects.create(business=self.business, client=client, quantity=1, unit_price=D("500000"), date=self.today)
        PymeCost.objects.create(business=self.business, category=category, item="x", amount=D("200000"), date=self.today)
        self.post(action="withdrawal", amount="100000", account_id=self.bank.id)
        self.post(action="income", amount="50000", account_id=self.bank.id)
        self.post(action="expense", amount="30000", account_id=self.bank.id, category_id=self.food.id)
        start = self.today.replace(day=1)
        money = wsvc.WalletMoney()
        totals, _ = wsvc.period_totals(wsvc.movement_rows(self.business, start, self.today, money), money,
                                       wsvc.business_profit_by_day(self.business, start, self.today))
        self.assertEqual(totals["business_profit"], D("300000"))
        self.assertEqual(totals["income"], D("350000"))  # ganancia neta + ingreso personal; el retiro no suma de nuevo
        self.assertEqual(totals["withdrawals"], D("100000"))
        self.assertEqual(totals["saved"], D("320000"))
        evolution = wsvc.monthly_evolution(self.business, self.today, money)
        self.assertEqual(evolution[-1]["income"], D("350000"))

    def test_evolution_can_be_filtered_by_category(self):
        transport = self.business.wallet_categories.get(name="Transporte")
        self.post(action="expense", amount="1000", account_id=self.cash.id, category_id=self.food.id)
        self.post(action="expense", amount="700", account_id=self.cash.id, category_id=transport.id)
        rows = wsvc.monthly_evolution(self.business, self.today, wsvc.WalletMoney(), category=self.food)
        self.assertEqual(rows[-1]["expense"], D("1000"))
        self.assertEqual(rows[-1]["income"], D("0"))
        page = self.client.get(self.url + f"?tab=evolucion&cat={self.food.id}")
        self.assertContains(page, "Últimos 12 meses · Alimentacion")

    def test_best_selling_product_is_first_in_sale_form(self):
        rare = PymeProduct.objects.create(business=self.business, code="a", name="Abiertas")
        best = PymeProduct.objects.create(business=self.business, code="b", name="Arabes")
        client = PymeClient.objects.create(business=self.business, name="C")
        for _ in range(3):
            PymeSale.objects.create(business=self.business, client=client, product=best, quantity=1, unit_price=1, date=self.today)
        PymeSale.objects.create(business=self.business, client=client, product=rare, quantity=1, unit_price=1, date=self.today)
        html = self.client.get(reverse("pyme_erp", kwargs={"slug": self.business.slug})).content.decode()
        select = html[html.index('name="line_product"'):]
        self.assertLess(select.index(">Arabes<"), select.index(">Abiertas<"))


class EvolutionCategoryDetailTests(WalletBase):
    def test_chips_bars_and_records_detail(self):
        transport = self.business.wallet_categories.get(name="Transporte")
        last_month = svc_add_months(self.today.replace(day=1), -1)
        self.post(action="expense", amount="1000", account_id=self.cash.id, category_id=self.food.id, description="super chino")
        self.post(action="expense", amount="400", account_id=self.cash.id, category_id=self.food.id, description="verduleria",
                  date=last_month.isoformat())
        self.post(action="expense", amount="700", account_id=self.cash.id, category_id=transport.id, description="nafta")

        def detail(html):
            start = html.index('id="detalle"')
            return html[start:html.index("</section>", start)]

        full = self.client.get(self.url + f"?tab=evolucion&cat={self.food.id}").content.decode()
        self.assertIn('class="cat-chip active"', full)
        page = detail(full)
        self.assertIn("super chino", page)
        self.assertIn("verduleria", page)
        self.assertNotIn("nafta", page)

        month_page = detail(self.client.get(self.url + f"?tab=evolucion&cat={self.food.id}&evo_mes={last_month:%Y-%m}").content.decode())
        self.assertIn("verduleria", month_page)
        self.assertNotIn("super chino", month_page)
        self.assertIn("Ver los 12 meses", month_page)

        groups = wsvc.category_records(self.business, self.food, last_month, self.today, wsvc.WalletMoney())
        self.assertEqual([g["total"] for g in groups], [D("1000"), D("400")])

    def test_invalid_month_falls_back_to_all(self):
        response = self.client.get(self.url + f"?tab=evolucion&cat={self.food.id}&evo_mes=zz-99")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Detalle de los últimos 12 meses")


def svc_add_months(value, months):
    from calculadora import pymes_services
    return pymes_services.add_months(value, months)


class NoticeCountdownTests(WalletBase):
    def test_countdown_shows_on_erp_and_wallet(self):
        erp = reverse("pyme_erp", kwargs={"slug": self.business.slug})
        for url in (erp, self.url):
            self.assertNotContains(self.client.get(url), 'id="pnModal"')
        self.business.notice_text = "Te quedan 24 hs de uso del sistema hasta realizar el pago."
        self.business.notice_link = "https://wa.me/5490000000000"
        self.business.notice_deadline = timezone.now() + timedelta(hours=24)
        self.business.save()
        for url in (erp, self.url):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertContains(response, 'id="pnModal"')
                self.assertContains(response, 'id="pnHours"')
                self.assertContains(response, "hasta realizar el pago")
                self.assertContains(response, "Contactar")

    def test_text_only_notice_without_countdown(self):
        self.business.notice_text = "Aviso simple"
        self.business.save()
        response = self.client.get(self.url)
        self.assertContains(response, "Aviso simple")
        self.assertNotContains(response, 'id="pnHours"')
