"""Billetera personal del ERP PyMEs (una por negocio) + asistente conversado."""

import json
from datetime import timedelta
from decimal import Decimal

from django.contrib import messages
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from . import pymes_assistant
from . import pymes_services as svc
from . import wallet_services as wsvc
from .models import (
    PersonalAccount,
    PersonalBudget,
    PersonalExpenseCategory,
    PersonalGoal,
    PersonalGoalContribution,
    PersonalInstallmentPlan,
    PersonalRecurring,
    PersonalTransfer,
    PersonalWalletMovement,
    PymeBusiness,
)
from .views_pymes import _urls

ZERO = Decimal("0")
TABS = {"inicio", "movimientos", "metas", "presupuesto", "evolucion", "config"}
ASSISTANT_LIMIT_PER_HOUR = 60


def _period(request, today):
    try:
        year = int(request.GET.get("anio") or today.year)
    except (TypeError, ValueError):
        year = today.year
    try:
        month = min(max(int(request.GET.get("mes") or today.month), 1), 12)
    except (TypeError, ValueError):
        month = today.month
    year = min(max(year, 2000), today.year + 1)
    start = today.replace(year=year, month=month, day=1)
    end = svc.add_months(start, 1) - timedelta(days=1)
    return year, month, start, end


class _Form:
    def __init__(self, request, business, today):
        self.post = request.POST
        self.user = request.user
        self.business = business
        self.today = today

    def text(self, name, length=180):
        return svc.normalize_name(self.post.get(name))[:length]

    def day(self, name="date"):
        return svc.parse_day(self.post.get(name), today=self.today)

    def money(self, name, label, **kwargs):
        return svc.parse_money(self.post.get(name), label=label, **kwargs)

    def account(self, name="account_id", required=True):
        value = self.post.get(name)
        if not value:
            if required:
                raise svc.FieldError("Cuenta: elegi una cuenta.")
            return None
        return get_object_or_404(PersonalAccount, pk=value, business=self.business)

    def category(self, name="category_id"):
        value = self.post.get(name)
        if not value:
            return None
        return get_object_or_404(PersonalExpenseCategory, pk=value, business=self.business)


# ============================================================
# Acciones
# ============================================================


def _act_movement(form, kind):
    account = form.account()
    PersonalWalletMovement.objects.create(
        business=form.business, created_by=form.user, kind=kind, date=form.day(), account=account,
        category=form.category(), amount=form.money("amount", "Monto", allow_zero=False),
        description=form.text("description"), notes=form.text("notes", 240),
    )
    return ("Gasto guardado." if kind == "expense" else "Ingreso guardado."), "movimientos"


def _act_movement_update(form):
    movement = get_object_or_404(PersonalWalletMovement, pk=form.post.get("movement_id"), business=form.business)
    if form.post.get("kind") in ("expense", "income"):
        movement.kind = form.post["kind"]
    movement.date = form.day()
    movement.account = form.account()
    movement.category = form.category()
    movement.amount = form.money("amount", "Monto", allow_zero=False)
    movement.description = form.text("description")
    movement.notes = form.text("notes", 240)
    movement.save()
    return "Movimiento actualizado.", "movimientos"


def _act_movement_delete(form):
    movement = get_object_or_404(PersonalWalletMovement, pk=form.post.get("movement_id"), business=form.business)
    movement.soft_delete(form.user)
    return "Movimiento enviado a la papelera.", "movimientos"


def _act_movement_restore(form):
    movement = get_object_or_404(PersonalWalletMovement.all_objects, pk=form.post.get("movement_id"), business=form.business)
    movement.restore()
    return "Movimiento restaurado.", "movimientos"


def _act_withdrawal(form):
    PersonalWalletMovement.objects.create(
        business=form.business, created_by=form.user, kind=PersonalWalletMovement.INCOME,
        source=PersonalWalletMovement.SOURCE_WITHDRAWAL, category=wsvc.withdrawal_category(form.business),
        account=form.account(), date=form.day(), amount=form.money("amount", "Monto del retiro", allow_zero=False),
        description=f"Retiro de {form.business.name}", notes=form.text("notes", 240),
    )
    return "Retiro registrado.", "inicio"


def _act_transfer(form):
    source = form.account("from_account_id")
    target = form.account("to_account_id")
    if source == target:
        raise svc.FieldError("Transferencia: elegi dos cuentas distintas.")
    amount_from = form.money("amount_from", "Importe que sale", allow_zero=False)
    if source.currency == target.currency:
        amount_to = amount_from
    else:
        amount_to = form.money("amount_to", f"Importe que entra en {target.name} ({target.currency})", allow_zero=False)
    PersonalTransfer.objects.create(
        business=form.business, created_by=form.user, date=form.day(), from_account=source, to_account=target,
        amount_from=amount_from, amount_to=amount_to, notes=form.text("notes", 240),
    )
    return "Transferencia guardada.", "movimientos"


def _act_transfer_delete(form):
    transfer = get_object_or_404(PersonalTransfer, pk=form.post.get("transfer_id"), business=form.business)
    transfer.soft_delete(form.user)
    return "Transferencia enviada a la papelera.", "movimientos"


def _act_installments(form):
    count = int(svc.parse_quantity(form.post.get("installments"), label="Cuotas"))
    if not 1 <= count <= 60:
        raise svc.FieldError("Cuotas: entre 1 y 60.")
    description = form.text("description")
    if not description:
        raise svc.FieldError("Descripcion: es obligatoria (ej: Heladera).")
    plan = PersonalInstallmentPlan.objects.create(
        business=form.business, created_by=form.user, description=description, category=form.category(),
        account=form.account(), total_amount=form.money("total_amount", "Importe total", allow_zero=False),
        installments=count, first_date=form.day("first_date"),
    )
    wsvc.create_installments(plan, form.user)
    return f"{description}: {count} cuotas cargadas.", "movimientos"


def _act_installment_plan_delete(form):
    plan = get_object_or_404(PersonalInstallmentPlan, pk=form.post.get("plan_id"), business=form.business)
    for movement in plan.movements.all():
        movement.soft_delete(form.user)
    return f"Cuotas de {plan.description} enviadas a la papelera.", "movimientos"


def _act_recurring(form):
    description = form.text("description")
    if not description:
        raise svc.FieldError("Descripcion: es obligatoria (ej: Alquiler).")
    day = int(svc.parse_quantity(form.post.get("day_of_month") or "1", label="Dia del mes"))
    PersonalRecurring.objects.create(
        business=form.business, description=description, kind="income" if form.post.get("kind") == "income" else "expense",
        category=form.category(), account=form.account(required=False),
        amount=form.money("amount", "Monto", allow_zero=False), day_of_month=min(max(day, 1), 28),
    )
    return f"{description} agregado a los fijos del mes.", "presupuesto"


def _act_recurring_pay(form):
    recurring = get_object_or_404(PersonalRecurring, pk=form.post.get("recurring_id"), business=form.business)
    PersonalWalletMovement.objects.create(
        business=form.business, created_by=form.user, kind=recurring.kind, recurring=recurring,
        category=recurring.category, account=form.account(), date=form.day(),
        amount=form.money("amount", "Monto", allow_zero=False), description=recurring.description,
    )
    return f"{recurring.description} cargado.", form.post.get("return_tab") or "inicio"


def _act_recurring_toggle(form):
    recurring = get_object_or_404(PersonalRecurring, pk=form.post.get("recurring_id"), business=form.business)
    recurring.active = not recurring.active
    recurring.save(update_fields=["active"])
    return f"{recurring.description} {'activado' if recurring.active else 'pausado'}.", "presupuesto"


def _act_goal(form):
    name = form.text("name", 80)
    if not name:
        raise svc.FieldError("Nombre de la meta: es obligatorio.")
    deadline = None
    if form.post.get("deadline"):
        deadline = svc.safe_day(form.post.get("deadline"), default=None)
        if not deadline or deadline <= form.today:
            raise svc.FieldError("Fecha limite: tiene que ser una fecha futura.")
    PersonalGoal.objects.create(
        business=form.business, name=name, deadline=deadline,
        currency="USD" if form.post.get("currency") == "USD" else "ARS",
        target_amount=form.money("target_amount", "Objetivo", allow_zero=False),
    )
    return f"Meta {name} creada. A ahorrar!", "metas"


def _act_goal_contribution(form):
    goal = get_object_or_404(PersonalGoal, pk=form.post.get("goal_id"), business=form.business)
    raw = str(form.post.get("amount") or "").strip()
    negative = raw.startswith("-") or form.post.get("direction") == "out"
    amount = svc.parse_money(raw.lstrip("-"), label="Monto", allow_zero=False)
    PersonalGoalContribution.objects.create(goal=goal, amount=-amount if negative else amount, notes=form.text("notes"))
    saved = goal.contributions.aggregate(s=Sum("amount"))["s"] or ZERO
    if saved >= goal.target_amount and not goal.achieved_at:
        goal.achieved_at = timezone.now()
        goal.save(update_fields=["achieved_at"])
        return f"🎉 Llegaste a la meta {goal.name}!", "metas"
    return ("Sacaste plata de " if negative else "Apartaste plata para ") + goal.name + ".", "metas"


def _act_goal_archive(form):
    goal = get_object_or_404(PersonalGoal, pk=form.post.get("goal_id"), business=form.business)
    goal.archived = not goal.archived
    goal.save(update_fields=["archived"])
    return f"Meta {goal.name} {'archivada' if goal.archived else 'reactivada'}.", "metas"


def _act_account(form):
    name = form.text("name", 60)
    if not name:
        raise svc.FieldError("Nombre de la cuenta: es obligatorio.")
    if form.business.wallet_accounts.filter(name__iexact=name).exists():
        raise svc.FieldError(f"Ya existe la cuenta {name}.")
    kind = form.post.get("kind") if form.post.get("kind") in dict(PersonalAccount.KIND_CHOICES) else PersonalAccount.CASH
    balance = svc.parse_money(form.post.get("balance") or "0", label="Saldo actual")
    if kind == PersonalAccount.CARD:
        balance = -balance  # en una tarjeta, lo que se debe
    days = {}
    for field in ("closing_day", "due_day"):
        if form.post.get(field):
            days[field] = min(max(int(svc.parse_quantity(form.post.get(field), label="Dia")), 1), 31)
    PersonalAccount.objects.create(business=form.business, name=name, kind=kind, opening_balance=balance, **days)
    return f"Cuenta {name} creada.", "config"


def _act_account_set_balance(form):
    account = get_object_or_404(PersonalAccount, pk=form.post.get("account_id"), business=form.business)
    target = svc.parse_money(form.post.get("balance"), label="Saldo real")
    if account.kind == PersonalAccount.CARD:
        target = -target
    current = wsvc.account_balance(account, form.today)
    account.opening_balance += target - current
    account.save(update_fields=["opening_balance"])
    return f"Saldo de {account.name} corregido.", form.post.get("return_tab") or "config"


def _act_account_toggle(form):
    account = get_object_or_404(PersonalAccount, pk=form.post.get("account_id"), business=form.business)
    account.active = not account.active
    account.save(update_fields=["active"])
    return f"Cuenta {account.name} {'activada' if account.active else 'desactivada'}.", "config"


def _act_category(form):
    name = form.text("category_name", 80)
    if name:
        PersonalExpenseCategory.objects.get_or_create(
            business=form.business, name=name,
            defaults={"kind": "income" if form.post.get("kind") == "income" else "expense", "color": form.text("color", 20) or "#776b5e"},
        )
    return "Categoria agregada.", "config"


def _act_category_toggle(form):
    category = get_object_or_404(PersonalExpenseCategory, pk=form.post.get("category_id"), business=form.business)
    category.active = not category.active
    category.save(update_fields=["active"])
    return f"{category.name} {'activada' if category.active else 'desactivada'}.", "config"


def _act_budget(form, year, month):
    category = get_object_or_404(PersonalExpenseCategory, pk=form.post.get("category_id"), business=form.business)
    PersonalBudget.objects.update_or_create(
        category=category, year=year, month=month,
        defaults={"amount": form.money("amount", "Presupuesto", required=False)},
    )
    return f"Presupuesto de {category.name} guardado (se repite los meses siguientes).", "presupuesto"


def _act_settings(form, wallet_settings):
    since = svc.safe_day(form.post.get("withdrawals_since"), default=None)
    if since:
        wallet_settings.withdrawals_since = since
    wallet_settings.cushion_months = svc.parse_quantity(form.post.get("cushion_months") or "0", label="Meses de colchon", allow_zero=True)
    wallet_settings.save(update_fields=["withdrawals_since", "cushion_months", "updated_at"])
    return "Configuracion de retiros guardada.", "inicio"


SIMPLE_ACTIONS = {
    "expense": lambda f: _act_movement(f, "expense"),
    "income": lambda f: _act_movement(f, "income"),
    "movement_update": _act_movement_update,
    "movement_delete": _act_movement_delete,
    "movement_restore": _act_movement_restore,
    "withdrawal": _act_withdrawal,
    "transfer": _act_transfer,
    "transfer_delete": _act_transfer_delete,
    "installments": _act_installments,
    "installment_plan_delete": _act_installment_plan_delete,
    "recurring": _act_recurring,
    "recurring_pay": _act_recurring_pay,
    "recurring_toggle": _act_recurring_toggle,
    "goal": _act_goal,
    "goal_contribution": _act_goal_contribution,
    "goal_archive": _act_goal_archive,
    "account": _act_account,
    "account_set_balance": _act_account_set_balance,
    "account_toggle": _act_account_toggle,
    "category": _act_category,
    "category_toggle": _act_category_toggle,
}


# ============================================================
# Vista principal
# ============================================================

def pyme_wallet(request, slug):
    business = get_object_or_404(PymeBusiness, slug=slug)
    urls = _urls(business)
    if not business.user_can_access(request.user):
        return redirect(urls["erp"])

    today = timezone.localdate()
    wallet_settings = wsvc.ensure_setup(business)
    year, month, start, end = _period(request, today)

    def back(tab):
        return_url = request.POST.get("return_url") if request.method == "POST" else None
        if return_url and return_url.startswith("/") and url_has_allowed_host_and_scheme(return_url, allowed_hosts={request.get_host()}):
            return redirect(return_url)
        tab = tab if tab in TABS else "inicio"
        url = f"{urls['wallet']}?tab={tab}&anio={year}&mes={month}"
        # Despues de guardar, los formularios siguen con la ultima fecha usada (no vuelven a hoy).
        used = svc.safe_day(request.POST.get("date") or request.POST.get("first_date"), default=None) if request.method == "POST" else None
        if used:
            url += f"&fecha={used.isoformat()}"
        return redirect(url)

    if request.method == "POST" and not business.user_can_edit(request.user):
        messages.error(request, "Tu usuario es de solo lectura: podés ver todo, pero no cargar, editar ni borrar.")
        return back("inicio")

    if request.method == "POST":
        action = request.POST.get("action")
        form = _Form(request, business, today)
        try:
            with transaction.atomic():
                if action == "budget":
                    message, tab = _act_budget(form, year, month)
                elif action == "settings":
                    message, tab = _act_settings(form, wallet_settings)
                elif action in SIMPLE_ACTIONS:
                    message, tab = SIMPLE_ACTIONS[action](form)
                else:
                    return back("inicio")
        except svc.FieldError as error:
            messages.error(request, str(error))
            return back(request.POST.get("return_tab") or "inicio")
        messages.success(request, message)
        return back(request.POST.get("return_tab") or tab)

    session_key = f"wallet_currency_{business.slug}"
    if request.GET.get("moneda") in ("ARS", "USD"):
        request.session[session_key] = request.GET["moneda"]
    has_usd_accounts = business.wallet_accounts.filter(kind=PersonalAccount.USD).exists()
    money = wsvc.WalletMoney.load(request.session.get(session_key, "ARS"), need_rates=True)

    entry_date = svc.safe_day(request.GET.get("fecha"), default=today)
    if entry_date > today + timedelta(days=svc.MAX_FUTURE_DAYS):
        entry_date = today

    rows = wsvc.movement_rows(business, start, end, money)
    totals, bars = wsvc.period_totals(rows, money, wsvc.business_profit_by_day(business, start, end))
    prev_start = svc.add_months(start, -1)
    prev_end = start - timedelta(days=1)
    prev_rows = wsvc.movement_rows(business, prev_start, prev_end, money)
    prev_totals, prev_bars = wsvc.period_totals(prev_rows, money, wsvc.business_profit_by_day(business, prev_start, prev_end))

    evolution_category = None
    if request.GET.get("cat"):
        evolution_category = business.wallet_categories.filter(pk=request.GET["cat"], kind="expense").first() if request.GET["cat"].isdigit() else None

    spent_ars = {}
    for row in rows:
        movement = row["movement"]
        if movement.kind == "expense" and movement.category_id:
            spent_ars[movement.category_id] = spent_ars.get(movement.category_id, ZERO) + row["ars"]
    budgets = wsvc.budget_rows(business, year, month, spent_ars, money, end)

    balances, balance_totals = wsvc.account_balances(business, today, money)
    pending = wsvc.pending_recurring(business, today)
    card_alerts = wsvc.card_due_alerts(balances, today)
    goals = wsvc.goals_status(business, today)
    withdrawal = wsvc.withdrawal_suggestion(business, wallet_settings, today)
    is_current_month = (year, month) == (today.year, today.month)
    insights = wsvc.insights(
        today=today, totals=totals, previous_totals=prev_totals, bars=bars if is_current_month else [],
        previous_bars=prev_bars, budgets=budgets if is_current_month else [], pending=pending,
        card_alerts=card_alerts, goals=goals, withdrawal=withdrawal, balances=balances, money=money,
    )

    evolution = wsvc.monthly_evolution(business, today, money, category=evolution_category)
    evolution_month = None
    evolution_records = []
    if evolution_category:
        records_start, records_end = svc.add_months(svc.month_start(today), -11), today
        try:
            year_str, month_str = (request.GET.get("evo_mes") or "").split("-")
            evolution_month = today.replace(year=int(year_str), month=int(month_str), day=1)
            if records_start <= evolution_month <= today:
                records_start, records_end = evolution_month, svc.add_months(evolution_month, 1) - timedelta(days=1)
            else:
                evolution_month = None
        except (ValueError, TypeError):
            evolution_month = None
        evolution_records = wsvc.category_records(business, evolution_category, records_start, records_end, money)

    history_date = svc.safe_day(request.GET.get("hist_fecha"), default=None)
    history_qs = business.wallet_movements.select_related("category", "account").filter(date__lte=today + timedelta(days=7))
    if history_date:
        history_qs = history_qs.filter(date=history_date)
    history_page = Paginator(history_qs, 15).get_page(request.GET.get("page") or 1)
    for movement in history_page.object_list:
        movement.display_amount = money(money.to_ars(movement.amount, movement.currency, movement.date), movement.date)

    categories = list(business.wallet_categories.all())
    accounts = list(business.wallet_accounts.all())
    active_accounts = [a for a in accounts if a.active]
    years = sorted({d.year for d in business.wallet_movements.dates("date", "year")} | {today.year}, reverse=True)


    return render(request, "calculadora/pymes_wallet.html", {
        "business": business,
        "can_edit": business.user_can_edit(request.user),
        "urls": urls,
        "today": today,
        "money": money,
        "has_usd_accounts": has_usd_accounts,
        "settings": wallet_settings,
        "year": year,
        "month": month,
        "period_start": start,
        "period_end": end,
        "is_current_month": is_current_month,
        "years": years,
        "months": svc.MONTHS,
        "totals": totals,
        "prev_totals": prev_totals,
        "bars": bars,
        "daily": wsvc.daily_rows(rows, money),
        "evolution": evolution,
        "evolution_average": (sum((r["expense"] for r in evolution), ZERO) / len(evolution)) if evolution else ZERO,
        "evolution_category": evolution_category,
        "evolution_month": evolution_month,
        "evolution_records": evolution_records,
        "entry_date": entry_date,
        "budgets": budgets,
        "balances": balances,
        "balance_totals": balance_totals,
        "usd_purchases": wsvc.usd_purchases(business, money, today) if has_usd_accounts else [],
        "pending": pending,
        "card_alerts": card_alerts,
        "installments_upcoming": wsvc.upcoming_installments(business, today),
        "installment_plans": business.wallet_installment_plans.select_related("account").filter(movements__deleted_at__isnull=True).distinct()[:10],
        "recurring": business.wallet_recurring.select_related("category", "account").order_by("-active", "day_of_month"),
        "goals": goals,
        "archived_goals": business.wallet_goals.filter(archived=True),
        "withdrawal": withdrawal,
        "insights": insights,
        "history_page": history_page,
        "history_date": history_date,
        "transfers": business.wallet_transfers.select_related("from_account", "to_account")[:10],
        "trash": PersonalWalletMovement.all_objects.filter(business=business, deleted_at__isnull=False, deleted_by__isnull=False, deleted_at__gte=timezone.now() - timedelta(days=30)).select_related("category")[:10],
        "categories": categories,
        "expense_categories": [c for c in categories if c.active and c.kind == "expense"],
        "income_categories": [c for c in categories if c.active and c.kind == "income"],
        "accounts": accounts,
        "active_accounts": active_accounts,
        "account_kinds": PersonalAccount.KIND_CHOICES,
        "assistant_data": pymes_assistant.page_data(business, urls),
        "assistant_enabled": pymes_assistant.is_configured(),
        "assistant_page": "billetera",
    })


@require_POST
def pyme_assistant(request, slug):
    business = get_object_or_404(PymeBusiness, slug=slug)
    if not business.user_can_access(request.user):
        return JsonResponse({"error": "Sesion vencida, volve a entrar."}, status=403)
    key = f"pyme_assistant_rate_{request.user.pk}"
    count = cache.get(key, 0)
    if count >= ASSISTANT_LIMIT_PER_HOUR:
        return JsonResponse({"reply": "Llegaste al limite de mensajes por hora. Proba en un rato.", "proposals": []})
    cache.set(key, count + 1, 3600)
    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Pedido invalido."}, status=400)
    try:
        result = pymes_assistant.chat(
            business, payload.get("message"), payload.get("history"),
            user=request.user, page=payload.get("page"), urls=_urls(business),
        )
    except pymes_assistant.AssistantUnavailable as error:
        return JsonResponse({"reply": str(error), "proposals": []})
    except Exception:
        pymes_assistant.logger.exception("Error del asistente")
        return JsonResponse({"reply": "No me pude conectar con el asistente. Proba de nuevo en un momento.", "proposals": []})
    return JsonResponse(result)
