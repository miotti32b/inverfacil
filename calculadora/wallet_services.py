"""Billetera personal del ERP PyMEs: saldos, cuotas, gastos fijos, metas, retiros y sugerencias.

Todo se calcula en pesos (las cuentas en dolares se pasan con el blue del dia de cada movimiento)
y recien al mostrar se convierte a la moneda elegida.
"""

from collections import defaultdict
from datetime import date, timedelta
from decimal import ROUND_DOWN, Decimal

from django.db.models import Q, Sum
from django.utils import timezone

from . import pymes_services as svc

ZERO = Decimal("0")
HUNDRED = Decimal("100")

DEFAULT_EXPENSE_CATEGORIES = [
    ("Alimentacion", "#22a06b"), ("Vivienda", "#f04438"), ("Transporte", "#0e7490"), ("Salud", "#c026d3"),
    ("Educacion", "#7c3aed"), ("Familia", "#ea580c"), ("Viajes", "#0284c7"), ("Salidas", "#db2777"),
    ("Indumentaria", "#475569"), ("Tecnologia", "#4f46e5"), ("Servicios", "#ca8a04"), ("Impuestos", "#b91c1c"),
    ("Tarjeta / cuotas", "#9333ea"), ("Otros", "#776b5e"),
]
DEFAULT_INCOME_CATEGORIES = [
    ("Retiro del negocio", "#087443"), ("Sueldo", "#15803d"), ("Alquileres cobrados", "#0e7490"), ("Otros ingresos", "#776b5e"),
]
WITHDRAWAL_CATEGORY = "Retiro del negocio"


# ============================================================
# Moneda
# ============================================================


class WalletMoney(svc.Money):
    """Ademas de pesos -> moneda de pantalla, convierte importes de cuentas en dolares a pesos."""

    def __init__(self, currency="ARS", rates=None):
        super().__init__(currency, rates)
        self.has_rates = bool(self.values)

    @classmethod
    def load(cls, currency, need_rates=False):
        from .models import BlueDollarRate

        rates = []
        if currency == "USD" or need_rates:
            rates = list(BlueDollarRate.objects.filter(sell__gt=0).order_by("date").values_list("date", "sell"))
        return cls(currency, rates)

    def to_ars(self, amount, currency, day):
        amount = amount or ZERO
        if currency != "USD":
            return amount
        rate = self.rate_for(day)
        return amount * rate if rate else ZERO

    def today_rate(self):
        return self.rate_for(timezone.localdate())


# ============================================================
# Puesta en marcha
# ============================================================


def ensure_setup(business):
    """Crea configuracion, categorias y una cuenta de efectivo la primera vez. Despues no escribe nada."""
    from .models import PersonalAccount, PersonalExpenseCategory, PersonalWalletSettings

    settings_obj = PersonalWalletSettings.objects.filter(business=business).first()
    if settings_obj is None:
        settings_obj = PersonalWalletSettings.objects.create(
            business=business, withdrawals_since=svc.month_start(timezone.localdate()),
        )
    if not business.wallet_categories.exists():
        PersonalExpenseCategory.objects.bulk_create(
            [PersonalExpenseCategory(business=business, name=n, color=c, kind="expense") for n, c in DEFAULT_EXPENSE_CATEGORIES]
            + [PersonalExpenseCategory(business=business, name=n, color=c, kind="income") for n, c in DEFAULT_INCOME_CATEGORIES]
        )
    if not business.wallet_accounts.exists():
        PersonalAccount.objects.create(business=business, name="Efectivo", kind=PersonalAccount.CASH)
    return settings_obj


def withdrawal_category(business):
    from .models import PersonalExpenseCategory

    category, _ = PersonalExpenseCategory.objects.get_or_create(
        business=business, name=WITHDRAWAL_CATEGORY, defaults={"kind": "income", "color": "#087443"},
    )
    return category


# ============================================================
# Cuentas y saldos
# ============================================================


def account_balances(business, today, money):
    """Saldo de cada cuenta a hoy (en su moneda y en pesos). Las tarjetas muestran ademas las cuotas futuras."""
    from .models import PersonalTransfer, PersonalWalletMovement

    accounts = list(business.wallet_accounts.filter(active=True))
    flows = defaultdict(lambda: ZERO)
    future = defaultdict(lambda: ZERO)
    for row in (
        PersonalWalletMovement.objects.filter(business=business, account__isnull=False)
        .values("account_id", "kind", "date").annotate(total=Sum("amount"))
    ):
        sign = 1 if row["kind"] == PersonalWalletMovement.INCOME else -1
        if row["date"] > today:
            future[row["account_id"]] += sign * row["total"]
        else:
            flows[row["account_id"]] += sign * row["total"]
    for row in PersonalTransfer.objects.filter(business=business, date__lte=today).values("from_account_id", "to_account_id", "amount_from", "amount_to"):
        flows[row["from_account_id"]] -= row["amount_from"]
        flows[row["to_account_id"]] += row["amount_to"]

    rows = []
    totals = {"available_ars": ZERO, "usd": ZERO, "card_debt_ars": ZERO, "net_worth_ars": ZERO}
    for account in accounts:
        balance = account.opening_balance + flows[account.id]
        balance_ars = money.to_ars(balance, account.currency, today)
        rows.append({
            "account": account,
            "balance": balance,
            "balance_ars": balance_ars,
            "future": future[account.id],
            "is_card": account.kind == account.CARD,
        })
        totals["net_worth_ars"] += balance_ars
        if account.kind == account.CARD:
            totals["card_debt_ars"] += -balance_ars if balance_ars < 0 else ZERO
        elif account.kind == account.USD:
            totals["usd"] += balance
        else:
            totals["available_ars"] += balance_ars
    return rows, totals


def account_balance(account, today):
    from .models import PersonalTransfer, PersonalWalletMovement

    total = account.opening_balance
    for kind, amount in account.movements.filter(date__lte=today).values_list("kind", "amount"):
        total += amount if kind == PersonalWalletMovement.INCOME else -amount
    total += PersonalTransfer.objects.filter(to_account=account, date__lte=today).aggregate(s=Sum("amount_to"))["s"] or ZERO
    total -= PersonalTransfer.objects.filter(from_account=account, date__lte=today).aggregate(s=Sum("amount_from"))["s"] or ZERO
    return total


def usd_purchases(business, money, today):
    """Compras de dolares (transferencias pesos -> cuenta en dolares) y cuanto valen hoy."""
    rows = []
    for transfer in business.wallet_transfers.select_related("from_account", "to_account").filter(to_account__kind="usd").exclude(from_account__kind="usd")[:12]:
        rate_today = money.rate_for(today)
        rows.append({
            "transfer": transfer,
            "rate": transfer.rate,
            "value_today": transfer.amount_to * rate_today if rate_today else None,
            "gain": (transfer.amount_to * rate_today - transfer.amount_from) if rate_today else None,
        })
    return rows


# ============================================================
# Movimientos del periodo y evolucion
# ============================================================


def movement_rows(business, start, end, money):
    """Movimientos del periodo con su importe en pesos (para sumar cuentas en dolares con las de pesos)."""
    rows = []
    for movement in business.wallet_movements.filter(date__gte=start, date__lte=end).select_related("category", "account"):
        rows.append({
            "movement": movement,
            "ars": money.to_ars(movement.amount, movement.currency, movement.date),
        })
    return rows


def business_profit_by_day(business, start, end):
    """Ganancia neta del ERP (ventas - costos) por dia, en pesos."""
    from .models import PymeCost, PymeSale

    days = defaultdict(lambda: ZERO)
    for row in PymeSale.objects.filter(business=business, date__gte=start, date__lte=end).values("date").annotate(total=Sum("total")):
        days[row["date"]] += row["total"] or ZERO
    for row in PymeCost.objects.filter(business=business, date__gte=start, date__lte=end).values("date").annotate(total=Sum("amount")):
        days[row["date"]] -= row["total"] or ZERO
    return days


def period_totals(rows, money, business_profit=None):
    """Totales del periodo.

    Lo que entra = ganancia neta del ERP + ingresos personales. Los retiros del negocio NO suman aparte
    (ya estan dentro de la ganancia neta); se muestran como dato y siguen moviendo el saldo de la cuenta.
    """
    from .models import PersonalWalletMovement

    totals = {"income": ZERO, "personal_income": ZERO, "business_profit": ZERO, "expense": ZERO, "withdrawals": ZERO}
    for day, value in (business_profit or {}).items():
        totals["business_profit"] += money(value, day)
    totals["income"] = totals["business_profit"]
    by_category = defaultdict(lambda: {"total": ZERO, "color": "#776b5e", "id": None})
    for row in rows:
        movement = row["movement"]
        value = money(row["ars"], movement.date)
        if movement.kind == PersonalWalletMovement.INCOME:
            if movement.source == PersonalWalletMovement.SOURCE_WITHDRAWAL:
                totals["withdrawals"] += value
            else:
                totals["income"] += value
                totals["personal_income"] += value
        else:
            totals["expense"] += value
            name = movement.category.name if movement.category_id else "Sin categoria"
            bucket = by_category[name]
            bucket["total"] += value
            bucket["id"] = movement.category_id
            if movement.category_id and movement.category.color:
                bucket["color"] = movement.category.color
    totals["saved"] = totals["income"] - totals["expense"]
    totals["savings_rate"] = totals["saved"] / totals["income"] * HUNDRED if totals["income"] else None
    bars = sorted(({"name": k, **v} for k, v in by_category.items()), key=lambda r: -r["total"])
    top = max([b["total"] for b in bars] + [Decimal("1")])
    for bar in bars:
        bar["percent"] = int(bar["total"] / top * HUNDRED)
    return totals, bars


def monthly_evolution(business, today, money, months=12, category=None):
    """Ultimos meses: lo que entra (ganancia neta del ERP + ingresos personales) vs. lo que se gasta.

    Con category, solo los gastos de esa categoria (para ver como evoluciona, ej. Alimentacion).
    """
    from .models import PersonalWalletMovement

    start = svc.add_months(svc.month_start(today), -(months - 1))
    buckets = {(m.year, m.month): {"income": ZERO, "expense": ZERO} for m in svc.iter_months(start, today)}
    movements = business.wallet_movements.filter(date__gte=start, date__lte=today).select_related("account")
    if category is not None:
        movements = movements.filter(kind=PersonalWalletMovement.EXPENSE, category=category)
    else:
        for day, value in business_profit_by_day(business, start, today).items():
            buckets[(day.year, day.month)]["income"] += money(value, day)
    for movement in movements:
        if movement.source == PersonalWalletMovement.SOURCE_WITHDRAWAL:
            continue  # ya esta dentro de la ganancia neta del negocio
        value = money(money.to_ars(movement.amount, movement.currency, movement.date), movement.date)
        key = "income" if movement.kind == PersonalWalletMovement.INCOME else "expense"
        buckets[(movement.date.year, movement.date.month)][key] += value
    rows = []
    for (year, month), values in buckets.items():
        saved = values["income"] - values["expense"]
        rows.append({
            "label": f"{svc.MONTH_NAMES[month][:3]} {str(year)[-2:]}",
            "year": year, "month": month, **values, "saved": saved,
            "rate": saved / values["income"] * HUNDRED if values["income"] else None,
        })
    top = max([max(r["income"], r["expense"]) for r in rows] + [Decimal("1")])
    for row in rows:
        row["income_pct"] = int(row["income"] / top * HUNDRED)
        row["expense_pct"] = int(row["expense"] / top * HUNDRED)
    return rows


def daily_rows(rows, money):
    from .models import PersonalWalletMovement

    days = defaultdict(lambda: {"income": ZERO, "expense": ZERO})
    for row in rows:
        movement = row["movement"]
        key = "income" if movement.kind == PersonalWalletMovement.INCOME else "expense"
        days[movement.date][key] += money(row["ars"], movement.date)
    result = [{"label": day.strftime("%d/%m"), **v, "net": v["income"] - v["expense"]} for day, v in sorted(days.items())][-18:]
    top = max([abs(r["net"]) for r in result] + [Decimal("1")])
    for row in result:
        row["percent"] = max(2, int(abs(row["net"]) / top * HUNDRED))
    return result


# ============================================================
# Presupuestos (se heredan del ultimo mes cargado)
# ============================================================


def budget_rows(business, year, month, spent_by_category_ars, money, day):
    from .models import PersonalBudget

    latest = {}
    for budget in PersonalBudget.objects.filter(category__business=business).filter(
        Q(year__lt=year) | Q(year=year, month__lte=month)
    ).order_by("category_id", "-year", "-month"):
        latest.setdefault(budget.category_id, budget)
    rows = []
    for category in business.wallet_categories.filter(active=True, kind="expense"):
        budget = latest.get(category.id)
        amount = budget.amount if budget else ZERO
        spent = spent_by_category_ars.get(category.id, ZERO)
        rows.append({
            "category": category,
            "amount_raw": amount,
            "amount": money(amount, day),
            "spent": money(spent, day),
            "inherited": bool(budget) and (budget.year, budget.month) != (year, month),
            "percent": int(spent / amount * HUNDRED) if amount else None,
        })
    rows.sort(key=lambda r: (r["percent"] is None, -(r["percent"] or 0), r["category"].name))
    return rows


# ============================================================
# Gastos fijos, cuotas y tarjeta
# ============================================================


def pending_recurring(business, today):
    """Gastos/ingresos fijos activos que todavia no se cargaron este mes."""
    month_start = svc.month_start(today)
    paid_ids = set(
        business.wallet_movements.filter(recurring__isnull=False, date__gte=month_start, date__lte=svc.add_months(month_start, 1) - timedelta(days=1))
        .values_list("recurring_id", flat=True)
    )
    rows = []
    for recurring in business.wallet_recurring.filter(active=True).select_related("category", "account"):
        if recurring.id in paid_ids:
            continue
        due = date(today.year, today.month, min(recurring.day_of_month, 28))
        rows.append({"recurring": recurring, "due": due, "overdue": due < today, "days": (due - today).days})
    rows.sort(key=lambda r: r["due"])
    return rows


def create_installments(plan, user=None):
    from .models import PersonalWalletMovement

    count = plan.installments
    base = (plan.total_amount / count).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    movements = []
    for number in range(1, count + 1):
        amount = base if number < count else plan.total_amount - base * (count - 1)
        movements.append(PersonalWalletMovement(
            business=plan.business, created_by=user, kind=PersonalWalletMovement.EXPENSE,
            date=svc.add_months(plan.first_date, number - 1), category=plan.category, account=plan.account,
            amount=amount, description=f"{plan.description} (cuota {number}/{count})",
            installment_plan=plan, installment_number=number,
        ))
    PersonalWalletMovement.objects.bulk_create(movements)


def upcoming_installments(business, today, months=4):
    """Cuanto se va en cuotas en los proximos meses."""
    end = svc.add_months(svc.month_start(today), months) - timedelta(days=1)
    buckets = defaultdict(lambda: ZERO)
    for day, amount in business.wallet_movements.filter(
        installment_plan__isnull=False, date__gte=svc.month_start(today), date__lte=end
    ).values_list("date", "amount"):
        buckets[(day.year, day.month)] += amount
    return [
        {"label": f"{svc.MONTH_NAMES[m.month]} {m.year}", "total": buckets.get((m.year, m.month), ZERO)}
        for m in svc.iter_months(today, end)
    ]


def card_due_alerts(balances, today, days_ahead=5):
    alerts = []
    for row in balances:
        account = row["account"]
        if not row["is_card"] or not account.due_day or row["balance"] >= 0:
            continue
        due = date(today.year, today.month, min(account.due_day, 28))
        if due < today:
            due = svc.add_months(due, 1)
        if (due - today).days <= days_ahead:
            alerts.append({"account": account, "due": due, "debt": -row["balance"], "days": (due - today).days})
    return alerts


# ============================================================
# Metas
# ============================================================


def goals_status(business, today):
    rows = []
    goals = business.wallet_goals.filter(archived=False).annotate(saved=Sum("contributions__amount"))
    for goal in goals:
        saved = goal.saved or ZERO
        remaining = max(goal.target_amount - saved, ZERO)
        progress = min(int(saved / goal.target_amount * HUNDRED), 100) if goal.target_amount else 0
        monthly_needed = None
        behind = False
        months_left = None
        if goal.deadline and remaining > 0:
            months_left = max((goal.deadline.year - today.year) * 12 + goal.deadline.month - today.month, 0) + 1
            monthly_needed = remaining / months_left
            total_days = max((goal.deadline - goal.created_at.date()).days, 1)
            elapsed = min(max((today - goal.created_at.date()).days, 0), total_days)
            expected = goal.target_amount * Decimal(elapsed) / Decimal(total_days)
            behind = saved + Decimal("0.01") < expected * Decimal("0.9")
        rows.append({
            "goal": goal, "saved": saved, "remaining": remaining, "progress": progress,
            "monthly_needed": monthly_needed, "months_left": months_left, "behind": behind,
            "done": remaining <= 0, "overdue": bool(goal.deadline and goal.deadline < today and remaining > 0),
        })
    return rows


# ============================================================
# Retiros del negocio
# ============================================================


def withdrawal_suggestion(business, wallet_settings, today):
    """Cuanto puede retirar sin dejar al negocio corto.

    ganancia del negocio desde la fecha elegida - lo ya retirado - colchon (N meses de costos promedio).
    """
    from .models import PersonalWalletMovement, PymeCost, PymeSale

    since = wallet_settings.withdrawals_since or svc.month_start(today)
    sales = PymeSale.objects.filter(business=business, date__gte=since, date__lte=today).aggregate(s=Sum("total"))["s"] or ZERO
    costs = PymeCost.objects.filter(business=business, date__gte=since, date__lte=today).aggregate(s=Sum("amount"))["s"] or ZERO
    withdrawn = business.wallet_movements.filter(
        source=PersonalWalletMovement.SOURCE_WITHDRAWAL, date__gte=since, date__lte=today
    ).aggregate(s=Sum("amount"))["s"] or ZERO

    last_full_month_end = svc.month_start(today) - timedelta(days=1)
    window_start = svc.add_months(svc.month_start(today), -3)
    window_costs = PymeCost.objects.filter(business=business, date__gte=window_start, date__lte=last_full_month_end).aggregate(s=Sum("amount"))["s"] or ZERO
    avg_monthly_costs = window_costs / 3
    cushion = avg_monthly_costs * wallet_settings.cushion_months
    profit = sales - costs
    unwithdrawn = profit - withdrawn
    return {
        "since": since,
        "profit": profit,
        "withdrawn": withdrawn,
        "unwithdrawn": unwithdrawn,
        "avg_monthly_costs": avg_monthly_costs,
        "cushion": cushion,
        "suggested": max(unwithdrawn - cushion, ZERO),
    }


# ============================================================
# Sugerencias ("que hacer hoy")
# ============================================================


def insights(*, today, totals, previous_totals, bars, previous_bars, budgets, pending, card_alerts, goals, withdrawal, balances, money):
    """Reglas simples y explicables. Cada una devuelve un texto corto y, si aplica, a que pestania ir."""
    sym = money.symbol
    items = []

    def add(level, text, tab=None):
        items.append({"level": level, "text": text, "tab": tab})

    def fmt(value):
        return f"{sym} {int(value):,}".replace(",", ".")

    for alert in card_alerts:
        when = "hoy" if alert["days"] == 0 else f"en {alert['days']} dias"
        add("bad", f"Vence {alert['account'].name} {when} ({alert['due']:%d/%m}): deuda {fmt(money(alert['debt'], today))}.", "inicio")
    overdue = [p for p in pending if p["overdue"]]
    if overdue:
        names = ", ".join(p["recurring"].description for p in overdue[:3])
        add("warn", f"Gastos fijos vencidos sin cargar: {names}.", "presupuesto")
    elif pending:
        add("info", f"Te faltan {len(pending)} gastos fijos de este mes (el proximo: {pending[0]['recurring'].description}, dia {pending[0]['due']:%d}).", "presupuesto")
    for row in balances:
        if not row["is_card"] and row["balance"] < 0:
            add("bad", f"{row['account'].name} quedo en negativo ({fmt(money(row['balance_ars'], today))}). Revisa si falta cargar un ingreso o corregi el saldo.", "config")
    for budget in budgets:
        if budget["percent"] is not None and budget["percent"] >= 100:
            add("bad", f"Te pasaste del presupuesto de {budget['category'].name}: {budget['percent']}% usado.", "presupuesto")
        elif budget["percent"] is not None and budget["percent"] >= 80:
            add("warn", f"{budget['category'].name} va por el {budget['percent']}% del presupuesto.", "presupuesto")
    previous = {bar["name"]: bar["total"] for bar in previous_bars}
    for bar in bars[:5]:
        before = previous.get(bar["name"])
        if before and bar["total"] > before * Decimal("1.25") and bar["total"] - before > 0:
            change = int((bar["total"] - before) / before * HUNDRED)
            add("warn", f"Gastaste {change}% mas en {bar['name']} que el mes pasado ({fmt(bar['total'])} vs {fmt(before)}).", "evolucion")
    if withdrawal and withdrawal["suggested"] > 0:
        add("good", f"Podes retirar hasta {fmt(money(withdrawal['suggested'], today))} del negocio sin tocar el colchon.", "inicio")
    for goal in goals:
        name = goal["goal"].name
        if goal["done"]:
            add("good", f"Llegaste a la meta {name}. Archivala o subi el objetivo.", "metas")
        elif goal["overdue"]:
            add("bad", f"La meta {name} vencio y falta {goal['remaining']:.0f} {goal['goal'].currency}.", "metas")
        elif goal["behind"] and goal["monthly_needed"]:
            add("warn", f"Vas atrasado con {name}: necesitas apartar {int(goal['monthly_needed']):,} {goal['goal'].currency} por mes.".replace(",", "."), "metas")
    rate = totals.get("savings_rate")
    previous_rate = previous_totals.get("savings_rate")
    if rate is not None and previous_rate is not None:
        if rate > previous_rate + 5:
            add("good", f"Este mes estas ahorrando el {int(rate)}% de lo que entra (el mes pasado {int(previous_rate)}%).", "evolucion")
        elif rate < 0:
            add("bad", f"Este mes gastaste mas de lo que entro ({fmt(-totals['saved'])} de diferencia).", "evolucion")
    order = {"bad": 0, "warn": 1, "good": 2, "info": 3}
    items.sort(key=lambda item: order[item["level"]])
    return items


def category_records(business, category, start, end, money):
    """Movimientos de gasto de una categoria, agrupados por mes (mas nuevo primero), con subtotales.

    Es el detalle que explica cada barra del grafico de evolucion filtrado por categoria.
    """
    from .models import PersonalWalletMovement

    groups = {}
    movements = (
        business.wallet_movements.filter(kind=PersonalWalletMovement.EXPENSE, category=category, date__gte=start, date__lte=end)
        .select_related("account").order_by("-date", "-created_at")
    )
    for movement in movements:
        key = (movement.date.year, movement.date.month)
        group = groups.setdefault(key, {
            "label": f"{svc.MONTH_NAMES[movement.date.month]} {movement.date.year}",
            "key": f"{movement.date.year}-{movement.date.month:02d}", "total": ZERO, "items": [],
        })
        value = money(money.to_ars(movement.amount, movement.currency, movement.date), movement.date)
        movement.display_amount = value
        group["total"] += value
        group["items"].append(movement)
    return [groups[key] for key in sorted(groups, reverse=True)]
