"""Logica de negocio del ERP PyMEs (Naif, Distribuidora Rodriguez, ...).

Separada de las vistas para poder testearla sin HTTP:
- parseo y validacion de lo que se carga en los formularios
- periodos de metricas y comparacion contra el periodo anterior
- conversion a USD blue del dia de cada movimiento
- metricas (ventas, costos fijos/variables, contribucion, clientes)
- cuenta corriente (saldos y antiguedad de deuda)
- stock de insumos
- registro de cambios (auditoria)
"""

from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.db.models import DecimalField, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.forms.models import model_to_dict

ZERO = Decimal("0")
HUNDRED = Decimal("100")

MONTHS = [
    (1, "Enero"), (2, "Febrero"), (3, "Marzo"), (4, "Abril"), (5, "Mayo"), (6, "Junio"),
    (7, "Julio"), (8, "Agosto"), (9, "Septiembre"), (10, "Octubre"), (11, "Noviembre"), (12, "Diciembre"),
]
MONTH_NAMES = dict(MONTHS)

MAX_FUTURE_DAYS = 7
MIN_DATE = date(2000, 1, 1)


# ============================================================
# Parseo y validacion
# ============================================================


class FieldError(ValueError):
    """Error de validacion con mensaje listo para mostrar al usuario."""


def _clean_number_text(value):
    return str(value if value is not None else "").strip().replace("$", "").replace(" ", "").replace("\xa0", "")


def parse_money(value, *, label, required=True, allow_zero=True):
    """Importes en formato argentino o internacional: "1.500", "1.500,50", "1500.5", "$ 2.000".

    Un solo separador seguido de exactamente 3 digitos se toma como separador de miles ("1.500" = 1500).
    """
    raw = _clean_number_text(value)
    if not raw:
        if required:
            raise FieldError(f"{label}: es obligatorio.")
        return ZERO
    if "," in raw and "." in raw:
        if raw.rfind(",") > raw.rfind("."):
            raw = raw.replace(".", "").replace(",", ".")
        else:
            raw = raw.replace(",", "")
    elif "," in raw:
        head, decimals = raw.rsplit(",", 1)
        raw = raw.replace(",", "") if len(decimals) == 3 and head else raw.replace(",", ".")
    elif "." in raw:
        head, decimals = raw.rsplit(".", 1)
        if len(decimals) == 3 and head:
            raw = raw.replace(".", "")
    return _to_decimal(raw, value, label=label, allow_zero=allow_zero)


def parse_quantity(value, *, label, allow_zero=False):
    """Cantidades (docenas, kilos): la coma o el punto son siempre decimales ("1,5" = "1.5" = 1.5)."""
    raw = _clean_number_text(value)
    if not raw:
        raise FieldError(f"{label}: es obligatorio.")
    raw = raw.replace(",", ".")
    if raw.count(".") > 1:
        raise FieldError(f"{label}: '{value}' no es un numero valido.")
    return _to_decimal(raw, value, label=label, allow_zero=allow_zero)


def parse_signed_quantity(value, *, label):
    raw = _clean_number_text(value).replace(",", ".")
    if not raw:
        raise FieldError(f"{label}: es obligatorio.")
    try:
        number = Decimal(raw)
    except InvalidOperation:
        raise FieldError(f"{label}: '{value}' no es un numero valido.")
    if not number.is_finite():
        raise FieldError(f"{label}: '{value}' no es un numero valido.")
    return number


def _to_decimal(raw, original, *, label, allow_zero):
    try:
        number = Decimal(raw)
    except InvalidOperation:
        raise FieldError(f"{label}: '{original}' no es un numero valido.")
    if not number.is_finite():
        raise FieldError(f"{label}: '{original}' no es un numero valido.")
    if number < 0:
        raise FieldError(f"{label}: no puede ser negativo.")
    if number == 0 and not allow_zero:
        raise FieldError(f"{label}: tiene que ser mayor a cero.")
    return number


def parse_day(value, *, today, label="Fecha"):
    """Fecha ISO (input type=date). Vacia = hoy. Rechaza fechas absurdas o muy en el futuro."""
    from django.utils.dateparse import parse_date

    raw = str(value or "").strip()
    if not raw:
        return today
    try:
        parsed = parse_date(raw)
    except ValueError:
        parsed = None
    if not parsed:
        raise FieldError(f"{label}: '{raw}' no es una fecha valida.")
    if parsed < MIN_DATE:
        raise FieldError(f"{label}: {parsed:%d/%m/%Y} es demasiado vieja.")
    if parsed > today + timedelta(days=MAX_FUTURE_DAYS):
        raise FieldError(f"{label}: {parsed:%d/%m/%Y} esta a mas de {MAX_FUTURE_DAYS} dias en el futuro.")
    return parsed


def safe_day(value, *, default):
    """Para filtros de lectura (GET): nunca falla, vuelve al default."""
    from django.utils.dateparse import parse_date

    try:
        return parse_date(str(value or "").strip()) or default
    except ValueError:
        return default


def normalize_name(value):
    return " ".join(str(value or "").split())


# ============================================================
# Fechas y periodos
# ============================================================


def month_start(value):
    return date(value.year, value.month, 1)


def add_months(value, months):
    """Suma meses manteniendo el dia (recortado al ultimo dia del mes destino)."""
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    if month == 12:
        last_day = 31
    else:
        last_day = (date(year, month + 1, 1) - timedelta(days=1)).day
    return date(year, month, min(value.day, last_day))


def iter_months(start, end):
    current = month_start(start)
    last = month_start(end)
    while current <= last:
        yield current
        current = add_months(current, 1)


@dataclass
class Period:
    key: str  # "6m" | "12m" | "ytd" | "custom"
    label: str
    start: date = None
    end: date = None
    years: list = field(default_factory=list)
    months: list = field(default_factory=list)

    @property
    def is_custom(self):
        return self.key == "custom"

    def apply(self, queryset):
        if self.is_custom:
            return queryset.filter(date__year__in=self.years, date__month__in=self.months)
        return queryset.filter(date__gte=self.start, date__lte=self.end)

    def month_keys(self):
        if self.is_custom:
            return sorted((year, month) for year in self.years for month in self.months)
        return [(m.year, m.month) for m in iter_months(self.start, self.end)]

    def previous(self):
        """Periodo equivalente anterior, para comparar."""
        if self.is_custom:
            years = [year - 1 for year in self.years]
            return Period(
                key="custom", years=years, months=list(self.months),
                label=f"{', '.join(str(y) for y in sorted(years, reverse=True))} - mismos meses",
            )
        if self.key == "ytd":
            start = date(self.start.year - 1, 1, 1)
            end = add_months(self.end, -12)
            return Period(key="ytd", start=start, end=end, label=f"{start:%d/%m/%Y} al {end:%d/%m/%Y}")
        span = 12 if self.key == "12m" else 6
        start = add_months(self.start, -span)
        end = add_months(self.end, -span)
        return Period(key=self.key, start=start, end=end, label=f"{start:%d/%m/%Y} al {end:%d/%m/%Y}")


def resolve_period(params, *, today, reference_day):
    """Lee rango=6m|12m|ytd o anio=..&mes=.. (multiples) de los parametros GET."""

    def ints(name, valid):
        values = []
        for raw in params.getlist(name):
            try:
                number = int(raw)
            except (TypeError, ValueError):
                continue
            if valid(number) and number not in values:
                values.append(number)
        return values

    years = ints("anio", lambda y: 2000 <= y <= today.year + 1)
    months = ints("mes", lambda m: 1 <= m <= 12)
    if years or months:
        years = sorted(years or [reference_day.year], reverse=True)
        months = sorted(months or [reference_day.month])
        month_label = ", ".join(MONTH_NAMES[m] for m in months)
        return Period(key="custom", years=years, months=months,
                      label=f"{', '.join(str(y) for y in years)} - {month_label}")

    key = params.get("rango", "6m")
    if key == "12m":
        return Period(key="12m", start=add_months(month_start(today), -11), end=today, label="Ultimos 12 meses")
    if key == "ytd":
        return Period(key="ytd", start=date(today.year, 1, 1), end=today, label=f"Anio actual {today.year}")
    return Period(key="6m", start=add_months(month_start(today), -5), end=today, label="Ultimos 6 meses")


# ============================================================
# Moneda: ARS o USD blue del dia
# ============================================================


class Money:
    """Convierte importes a la moneda de visualizacion usando el blue (venta) de cada dia."""

    do_not_call_in_templates = True  # en la plantilla se usan money.symbol / money.currency

    def __init__(self, currency="ARS", rates=None):
        rates = rates or []
        self.days = [day for day, _ in rates]
        self.values = [value for _, value in rates]
        self.currency = "USD" if currency == "USD" and self.values else "ARS"
        self.missing_rates = currency == "USD" and not self.values
        self.symbol = "US$" if self.currency == "USD" else "$"

    @classmethod
    def load(cls, currency):
        from .models import BlueDollarRate

        rates = []
        if currency == "USD":
            rates = list(BlueDollarRate.objects.filter(sell__gt=0).order_by("date").values_list("date", "sell"))
        return cls(currency, rates)

    def rate_for(self, day):
        if not self.values:
            return None
        index = bisect_right(self.days, day) - 1
        return self.values[max(index, 0)]

    def __call__(self, amount, day):
        amount = amount or ZERO
        if self.currency != "USD":
            return amount
        return amount / self.rate_for(day)


# ============================================================
# Metricas
# ============================================================


def pct_change(current, previous):
    if not previous:
        return None
    return (current - previous) / abs(previous) * HUNDRED


def _percent_of(value, maximum):
    if not maximum or maximum <= 0:
        return 0
    return max(0, min(100, int(value / maximum * HUNDRED)))


def load_period_rows(business, period):
    from .models import PymeCost, PymeSale

    sales = list(
        period.apply(PymeSale.objects.filter(business=business)).values(
            "date", "client_id", "client__name", "product_id", "product__name",
            "product__counts_as_unit", "quantity", "total", "paid",
        )
    )
    costs = list(
        period.apply(PymeCost.objects.filter(business=business)).values(
            "date", "amount", "category_id", "category__name", "category__cost_type", "category__show_in_metrics",
        )
    )
    return sales, costs


def summarize(sales, costs, money):
    """Totales del periodo ya convertidos a la moneda elegida."""
    from .models import PymeCostCategory

    totals = {
        "sales": ZERO, "unit_sales": ZERO, "units": ZERO, "unpaid": ZERO,
        "costs": ZERO, "variable_costs": ZERO, "fixed_costs": ZERO,
        "sale_count": len(sales), "cost_count": len(costs),
    }
    for row in sales:
        amount = money(row["total"], row["date"])
        totals["sales"] += amount
        if not row["paid"]:
            totals["unpaid"] += amount
        if row["product__counts_as_unit"] is not False:
            totals["units"] += row["quantity"] or ZERO
            totals["unit_sales"] += amount
    for row in costs:
        amount = money(row["amount"], row["date"])
        totals["costs"] += amount
        if row["category__cost_type"] == PymeCostCategory.FIXED:
            totals["fixed_costs"] += amount
        else:
            totals["variable_costs"] += amount
    units = totals["units"]
    totals["result"] = totals["sales"] - totals["costs"]
    totals["contribution"] = totals["sales"] - totals["variable_costs"]
    totals["margin_percent"] = totals["result"] / totals["sales"] * HUNDRED if totals["sales"] else ZERO
    totals["contribution_percent"] = totals["contribution"] / totals["sales"] * HUNDRED if totals["sales"] else ZERO
    totals["avg_price_per_unit"] = totals["unit_sales"] / units if units else ZERO
    totals["variable_cost_per_unit"] = totals["variable_costs"] / units if units else ZERO
    totals["cost_per_unit"] = totals["costs"] / units if units else ZERO
    # Punto de equilibrio: unidades necesarias para cubrir los costos fijos.
    unit_contribution = totals["avg_price_per_unit"] - totals["variable_cost_per_unit"]
    totals["break_even_units"] = totals["fixed_costs"] / unit_contribution if unit_contribution > 0 else None
    return totals


def comparison(current, previous):
    keys = ["sales", "costs", "result", "units", "contribution", "avg_price_per_unit"]
    rows = {}
    for key in keys:
        change = pct_change(current[key], previous[key])
        # Para costos, subir es malo.
        good = None if change is None else (change <= 0 if key == "costs" else change >= 0)
        rows[key] = {"previous": previous[key], "change": change, "good": good}
    return rows


def build_charts(period, sales, costs, money):
    daily = defaultdict(lambda: {"sales": ZERO, "units": ZERO, "costs": ZERO})
    monthly = defaultdict(lambda: {"sales": ZERO, "units": ZERO, "costs": ZERO})
    products = defaultdict(lambda: {"total": ZERO, "units": ZERO})
    clients = defaultdict(lambda: {"total": ZERO})
    cost_categories = defaultdict(lambda: ZERO)
    hidden_categories = {}

    for row in sales:
        amount = money(row["total"], row["date"])
        units = (row["quantity"] or ZERO) if row["product__counts_as_unit"] is not False else ZERO
        for bucket in (daily[row["date"]], monthly[(row["date"].year, row["date"].month)]):
            bucket["sales"] += amount
            bucket["units"] += units
        if row["product__name"]:
            products[row["product__name"]]["total"] += amount
            products[row["product__name"]]["units"] += units
        clients[row["client__name"]]["total"] += amount
    for row in costs:
        amount = money(row["amount"], row["date"])
        daily[row["date"]]["costs"] += amount
        monthly[(row["date"].year, row["date"].month)]["costs"] += amount
        if row["category__show_in_metrics"] is False:
            hidden_categories[row["category_id"]] = row["category__name"]
        else:
            cost_categories[(row["category_id"], row["category__name"])] += amount

    daily_rows = [
        {"label": day.strftime("%d/%m/%y"), **values, "result": values["sales"] - values["costs"]}
        for day, values in sorted(daily.items())
    ][-18:]
    max_daily = max([row["sales"] for row in daily_rows] + [Decimal("1")])
    for row in daily_rows:
        row["sales_percent"] = _percent_of(row["sales"], max_daily)
    daily_average = {"sales": ZERO, "units": ZERO}
    if daily_rows:
        daily_average = {
            "sales": sum(r["sales"] for r in daily_rows) / len(daily_rows),
            "units": sum(r["units"] for r in daily_rows) / len(daily_rows),
        }

    keys = period.month_keys() if not period.is_custom else sorted(monthly)
    monthly_rows = []
    for year, month in keys:
        values = monthly.get((year, month), {"sales": ZERO, "units": ZERO, "costs": ZERO})
        monthly_rows.append({
            "label": f"{MONTH_NAMES[month][:3]} {str(year)[-2:]}",
            **values,
            "result": values["sales"] - values["costs"],
        })
    max_units = max([row["units"] for row in monthly_rows] + [Decimal("1")])
    results = [row["result"] for row in monthly_rows]
    min_result = min(results + [ZERO])
    result_range = (max(results + [Decimal("1")]) - min_result) or Decimal("1")
    points = []
    for index, row in enumerate(monthly_rows):
        row["percent"] = _percent_of(row["units"], max_units)
        x = Decimal("50") if len(monthly_rows) == 1 else Decimal(index) / Decimal(len(monthly_rows) - 1) * HUNDRED
        y = Decimal("92") - (row["result"] - min_result) / result_range * Decimal("78")
        points.append(f"{x:.2f},{y:.2f}")

    cost_bars = [
        {"category_id": key[0], "category": key[1], "total": total}
        for key, total in sorted(cost_categories.items(), key=lambda i: -i[1])
    ]
    max_cost = max([row["total"] for row in cost_bars] + [Decimal("1")])
    for row in cost_bars:
        row["percent"] = _percent_of(row["total"], max_cost)

    top_product = max(products.items(), key=lambda i: i[1]["total"], default=None)
    top_client = max(clients.items(), key=lambda i: i[1]["total"], default=None)
    return {
        "daily_rows": daily_rows,
        "daily_average": daily_average,
        "monthly_rows": monthly_rows,
        "monthly_result_points": " ".join(points),
        "cost_bars": cost_bars,
        "hidden_cost_categories": sorted(({"id": k, "name": v} for k, v in hidden_categories.items()), key=lambda r: r["name"]),
        "top_product": {"name": top_product[0], **top_product[1]} if top_product else None,
        "top_client": {"name": top_client[0], **top_client[1]} if top_client else None,
    }


def client_rows(business, sales, money, variable_cost_per_unit):
    """Una fila por cliente: lo vendido en el periodo y la contribucion (venta - costo variable)."""
    from .models import PymeSale

    per_client = defaultdict(lambda: {"total": ZERO, "units": ZERO, "unit_sales": ZERO})
    for row in sales:
        bucket = per_client[row["client_id"]]
        amount = money(row["total"], row["date"])
        bucket["total"] += amount
        if row["product__counts_as_unit"] is not False:
            bucket["units"] += row["quantity"] or ZERO
            bucket["unit_sales"] += amount

    latest_price = (
        PymeSale.objects.filter(client=OuterRef("pk"), unit_price__gt=0)
        .order_by("-date", "-created_at").values("unit_price")[:1]
    )
    rows = []
    for client in business.clients.annotate(latest_price=Subquery(latest_price)).order_by("name"):
        data = per_client.get(client.id, {"total": ZERO, "units": ZERO, "unit_sales": ZERO})
        rows.append({
            "id": client.id,
            "name": client.name,
            "active": client.active,
            "current_price": client.current_price,
            "price_list": client.price_list,
            "latest_price": client.latest_price or ZERO,
            "units": data["units"],
            "total": data["total"],
            "avg_price": data["unit_sales"] / data["units"] if data["units"] else ZERO,
            "contribution": data["total"] - variable_cost_per_unit * data["units"],
        })
    rows.sort(key=lambda row: (-row["total"], row["name"].lower()))
    return rows


def product_price_hints(business):
    """Ultimo precio cobrado por producto (un solo query, sin N+1)."""
    from .models import PymeSale

    latest_price = (
        PymeSale.objects.filter(product=OuterRef("pk"), unit_price__gt=0)
        .order_by("-date", "-created_at").values("unit_price")[:1]
    )
    hints = {}
    for product in business.products.filter(active=True).annotate(latest_price=Subquery(latest_price)):
        price = product.latest_price or product.suggested_price
        hints[str(product.id)] = str(price) if price else ""
    return hints


# ============================================================
# Cuenta corriente
# ============================================================

AGING_BUCKETS = [(30, "0-30"), (60, "31-60"), (None, "+60")]


def receivables(business, today):
    """Saldo por cliente = ventas "a cobrar" - cobros registrados.

    Los cobros se aplican a la deuda mas vieja primero (FIFO); lo que queda se agrupa por antiguedad.
    """
    from .models import PymePayment, PymeSale

    debts = defaultdict(list)
    for row in (
        PymeSale.objects.filter(business=business, paid=False)
        .order_by("date", "id").values("client_id", "date", "total")
    ):
        debts[row["client_id"]].append((row["date"], row["total"]))
    paid = {
        row["client_id"]: row["total"]
        for row in PymePayment.objects.filter(business=business).values("client_id").annotate(total=Sum("amount"))
    }
    names = dict(business.clients.filter(id__in=set(debts) | set(paid)).values_list("id", "name"))

    rows = []
    totals = {"balance": ZERO, "0-30": ZERO, "31-60": ZERO, "+60": ZERO}
    for client_id in set(debts) | set(paid):
        credit = paid.get(client_id, ZERO)
        debt_total = sum((amount for _, amount in debts.get(client_id, [])), ZERO)
        buckets = {"0-30": ZERO, "31-60": ZERO, "+60": ZERO}
        oldest = None
        for day, amount in debts.get(client_id, []):
            applied = min(credit, amount)
            credit -= applied
            remaining = amount - applied
            if remaining <= 0:
                continue
            oldest = oldest or day
            age = (today - day).days
            for limit, label in AGING_BUCKETS:
                if limit is None or age <= limit:
                    buckets[label] += remaining
                    break
        balance = debt_total - paid.get(client_id, ZERO)
        if balance == 0:
            continue
        rows.append({
            "client_id": client_id,
            "name": names.get(client_id, "?"),
            "balance": balance,
            "buckets": buckets,
            "oldest_days": (today - oldest).days if oldest else 0,
        })
        totals["balance"] += balance
        for label in buckets:
            totals[label] += buckets[label]
    rows.sort(key=lambda row: -row["balance"])
    return rows, totals


# ============================================================
# Stock de insumos
# ============================================================


def supply_levels(business):
    from .models import PymeStockMovement

    alive = Q(movements__deleted_at__isnull=True)
    decimal = DecimalField(max_digits=14, decimal_places=3)

    def total(kind):
        return Coalesce(
            Sum("movements__quantity", filter=alive & Q(movements__kind=kind)), Value(ZERO), output_field=decimal
        )

    last_purchase = PymeStockMovement.objects.filter(
        supply=OuterRef("pk"), kind=PymeStockMovement.IN, cost__isnull=False,
        deleted_at__isnull=True, cost__deleted_at__isnull=True, quantity__gt=0,
    ).order_by("-date", "-created_at")
    supplies = (
        business.supplies.filter(active=True)
        .annotate(
            qty_in=total(PymeStockMovement.IN),
            qty_out=total(PymeStockMovement.OUT),
            qty_adjust=total(PymeStockMovement.ADJUST),
            last_cost_amount=Subquery(last_purchase.values("cost__amount")[:1]),
            last_cost_qty=Subquery(last_purchase.values("quantity")[:1]),
        )
        .order_by("name")
    )
    rows = []
    for supply in supplies:
        stock = supply.qty_in - supply.qty_out + supply.qty_adjust
        unit_cost = (supply.last_cost_amount / supply.last_cost_qty) if supply.last_cost_qty else None
        rows.append({
            "supply": supply,
            "stock": stock,
            "low": stock <= supply.min_stock and supply.min_stock > 0,
            "empty": stock <= 0,
            "unit_cost": unit_cost,
            "value": stock * unit_cost if unit_cost and stock > 0 else None,
        })
    return rows


def current_stock(supply):
    from .models import PymeStockMovement

    total = ZERO
    for kind, quantity in supply.movements.values_list("kind", "quantity"):
        total += -quantity if kind == PymeStockMovement.OUT else quantity
    return total


# ============================================================
# Auditoria
# ============================================================


def _json_safe(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    return value


def snapshot(instance):
    data = model_to_dict(instance)
    return {key: _json_safe(value) for key, value in data.items() if not isinstance(value, (list, set))}


def audit(business, user, action, instance, summary=""):
    from .models import PymeAuditLog

    PymeAuditLog.objects.create(
        business=business,
        user=user if user and user.is_authenticated else None,
        action=action,
        model_name=instance.__class__.__name__,
        object_id=instance.pk,
        summary=summary[:240],
        data=snapshot(instance),
    )
