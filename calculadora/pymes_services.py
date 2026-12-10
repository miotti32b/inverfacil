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
WEEKDAYS = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]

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
        raise FieldError(f"{label}: {parsed:%d/%m/%Y} está a más de {MAX_FUTURE_DAYS} días en el futuro.")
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
    key: str  # "mes" | "6m" | "12m" | "ytd" | "custom"
    label: str
    start: date = None
    end: date = None
    years: list = field(default_factory=list)
    months: list = field(default_factory=list)

    @property
    def is_custom(self):
        return self.key == "custom"

    @property
    def is_single_month(self):
        """Un solo mes: el grafico va por dia en lugar de por mes."""
        if self.is_custom:
            return len(self.years) == 1 and len(self.months) == 1
        return self.key == "mes"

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
        if self.key == "mes":
            start = add_months(self.start, -1)
            end = add_months(self.end, -1)
            return Period(key="mes", start=start, end=end, label=f"{start:%d/%m/%Y} al {end:%d/%m/%Y}")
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

    key = params.get("rango", "mes")
    if key == "6m":
        return Period(key="6m", start=add_months(month_start(today), -5), end=today, label="Últimos 6 meses")
    if key == "12m":
        return Period(key="12m", start=add_months(month_start(today), -11), end=today, label="Últimos 12 meses")
    if key == "ytd":
        return Period(key="ytd", start=date(today.year, 1, 1), end=today, label=f"Año actual {today.year}")
    return Period(key="mes", start=month_start(today), end=today, label=f"{MONTH_NAMES[today.month]} {today.year} (mes en curso)")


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
    # Punto de equilibrio en pesos: ventas necesarias para cubrir los fijos (sirve aunque se mezclen kg y unidades).
    contribution_ratio = totals["contribution"] / totals["sales"] if totals["sales"] else ZERO
    totals["break_even_sales"] = totals["fixed_costs"] / contribution_ratio if contribution_ratio > 0 else None
    totals["break_even_times"] = totals["sales"] / totals["break_even_sales"] if totals["break_even_sales"] else None
    totals["break_even_times_label"] = f"{totals['break_even_times']:.1f}".replace(".", ",") if totals["break_even_times"] else ""
    totals["avg_sale"] = totals["sales"] / totals["sale_count"] if totals["sale_count"] else ZERO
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
            "long_label": f"{MONTH_NAMES[month]} {year}",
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

    # Un solo mes: una barra por dia (todo el mes, o hasta hoy si es el mes en curso). Si no, por mes.
    by_day = period.is_single_month
    chart_rows = monthly_rows
    if by_day:
        if period.is_custom:
            first = date(period.years[0], period.months[0], 1)
            last = add_months(first, 1) - timedelta(days=1)
        else:
            first, last = period.start, period.end
        chart_rows = []
        day = first
        while day <= last:
            values = daily.get(day, {"sales": ZERO, "units": ZERO, "costs": ZERO})
            chart_rows.append({
                "label": str(day.day), "long_label": f"{WEEKDAYS[day.weekday()]} {day:%d/%m}",
                "sales": values["sales"], "costs": values["costs"], "result": values["sales"] - values["costs"],
            })
            day += timedelta(days=1)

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
        "monthly_json": [
            {"label": row["label"], "long": row["long_label"], "sales": float(row["sales"]), "costs": float(row["costs"]), "result": float(row["result"])}
            for row in chart_rows
        ],
        "chart_rows": chart_rows,
        "chart_by_day": by_day,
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
            "phone": client.phone,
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
    phones = dict(business.clients.filter(id__in=set(debts) | set(paid)).values_list("id", "phone"))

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
            "phone": phones.get(client_id, ""),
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


# ============================================================
# WhatsApp (links wa.me con mensaje armado)
# ============================================================


def normalize_phone(raw):
    """Celular argentino -> digitos para wa.me (549 + area + numero). "" si esta vacio.

    Acepta "351 15 612-3456", "0351 6123456", "+54 9 351 6123456", etc. Si no se puede interpretar,
    lanza FieldError para que la usuaria lo corrija.
    """
    import re

    digits = re.sub(r"\D", "", str(raw or ""))
    if not digits:
        return ""
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("54"):
        digits = digits[2:]
        if digits.startswith("9"):
            digits = digits[1:]
    if digits.startswith("0"):
        digits = digits[1:]
    # Saca el "15" que va despues del codigo de area (2 a 4 digitos) cuando sobra.
    if len(digits) == 12:
        for area_len in (2, 3, 4):
            if digits[area_len:area_len + 2] == "15":
                digits = digits[:area_len] + digits[area_len + 2:]
                break
    if len(digits) != 10:
        raise FieldError("Teléfono: cargalo con código de área, ej: 351 6123456 (10 números, sin 0 ni 15).")
    return "549" + digits


def format_phone(phone):
    """549XXXXXXXXXX -> '+54 9 XXX XXX-XXXX' aproximado para mostrar."""
    if not phone or len(phone) != 13:
        return phone or ""
    local = phone[3:]
    return f"+54 9 {local[:3]} {local[3:6]}-{local[6:]}"


def money_text(value):
    whole = int((Decimal(value or 0)).quantize(Decimal("1")))
    return f"$ {whole:,}".replace(",", ".")


def whatsapp_link(phone, text):
    from urllib.parse import quote

    if not phone:
        return ""
    return f"https://wa.me/{phone}?text={quote(text)}"


def first_name(name):
    return (name or "").strip().split(" ")[0] or name


def collection_message(business, client_name, balance):
    text = f"¡Hola {first_name(client_name)}! Te escribimos de {business.name}. Te recordamos que tenés un saldo pendiente de {money_text(balance)}."
    if business.wa_payment_info.strip():
        text += f"\n\n{business.wa_payment_info.strip()}"
    return text + "\n\n¡Muchas gracias!"


def offer_message(business, client_name):
    body = business.wa_offer_message.strip()
    if not body:
        return ""
    return f"¡Hola {first_name(client_name)}! Te escribimos de {business.name}.\n\n{body}"


def order_message(business, order, total):
    return (
        f"¡Hola {first_name(order.client.name)}! Te paso el comprobante de tu pedido N° {order.number} "
        f"de {business.name} por {money_text(total)}. ¡Muchas gracias por tu compra!"
    )


# ============================================================
# Productos: stock de reventa y margen por producto
# ============================================================

COST_WINDOW_DAYS = 90


def product_margins(business, period, today):
    """Una fila por producto (mercaderia) con stock, costo promedio y margen del periodo.

    - Stock (solo reventa) = compras - ventas + ajustes, de toda la historia: no se guarda, se calcula.
    - Costo promedio = importe / cantidad de las compras de los ultimos 90 dias (si no hay, de todas).
    - Margen = precio promedio cobrado en el periodo - costo promedio. Montos en pesos.
    """
    from .models import PymeCost, PymeProduct, PymeProductAdjustment, PymeSale

    def by_product(queryset, **sums):
        return {row.pop("product_id"): row for row in queryset.values("product_id").annotate(**sums)}

    from .models import PymeProduction

    purchases = PymeCost.objects.filter(business=business, product__isnull=False, product_quantity__gt=0)
    bought = by_product(purchases, qty=Sum("product_quantity"))
    product_costs = product_avg_costs(business, today)
    supply_costs = supply_unit_costs(business)
    produced = by_product(PymeProduction.objects.filter(business=business), qty=Sum("quantity"))
    sold = by_product(PymeSale.objects.filter(business=business, product__isnull=False), qty=Sum("quantity"))
    adjusted = by_product(PymeProductAdjustment.objects.filter(business=business), qty=Sum("quantity"))
    in_period = by_product(
        period.apply(PymeSale.objects.filter(business=business, product__isnull=False)),
        qty=Sum("quantity"), amount=Sum("total"),
    )

    rows = []
    products = business.products.filter(counts_as_unit=True).prefetch_related("recipe_lines__supply", "recipe_lines__ingredient")
    for product in products.order_by("-active", "name"):
        period_row = in_period.get(product.id, {})
        if not product.active and not period_row:
            continue
        resale = product.kind == PymeProduct.RESALE
        recipe = None
        if resale:
            avg_cost = product_costs.get(product.id)
        else:
            recipe = recipe_breakdown(product, supply_costs, product_costs)
            avg_cost = recipe["unit_cost"] if recipe and not recipe["missing"] else None
        qty = period_row.get("qty") or ZERO
        amount = period_row.get("amount") or ZERO
        avg_price = amount / qty if qty else None
        unit_margin = avg_price - avg_cost if avg_price is not None and avg_cost is not None else None
        stock = None
        incoming = bought.get(product.id, {}).get("qty") if resale else produced.get(product.id, {}).get("qty")
        if resale or incoming:
            stock = (incoming or ZERO) - (sold.get(product.id, {}).get("qty") or ZERO) + (adjusted.get(product.id, {}).get("qty") or ZERO)
        rows.append({
            "product": product,
            "resale": resale,
            "unit": "kg" if product.sale_unit == "kg" else business.unit_short,
            "stock": stock,
            "stock_value": stock * avg_cost if stock is not None and avg_cost is not None and stock > 0 else None,
            "avg_cost": avg_cost,
            "avg_price": avg_price,
            "unit_margin": unit_margin,
            "margin_pct": (unit_margin / avg_price * 100) if unit_margin is not None and avg_price else None,
            "qty": qty,
            "sales": amount,
            "gross_profit": amount - qty * avg_cost if avg_cost is not None else None,
            "no_purchases": resale and avg_cost is None,
            "recipe": recipe,
        })
    rows.sort(key=lambda row: (not row["product"].active, -(row["sales"] or ZERO)))
    return rows


def product_stock(product):
    """Stock actual de un producto de reventa = compras - ventas + ajustes."""
    from .models import PymeCost, PymeProductAdjustment, PymeSale

    bought = PymeCost.objects.filter(product=product).aggregate(v=Sum("product_quantity"))["v"] or ZERO
    sold = PymeSale.objects.filter(product=product).aggregate(v=Sum("quantity"))["v"] or ZERO
    adjusted = PymeProductAdjustment.objects.filter(product=product).aggregate(v=Sum("quantity"))["v"] or ZERO
    return bought - sold + adjusted


# ============================================================
# Recetas: costo de cada ingrediente y de la receta
# ============================================================


def product_avg_costs(business, today):
    """Costo promedio por unidad de cada producto de reventa: compras de los ultimos 90 dias (si no, de todas)."""
    from .models import PymeCost

    purchases = PymeCost.objects.filter(business=business, product__isnull=False, product_quantity__gt=0)
    costs = {}
    for queryset in (purchases, purchases.filter(date__gt=today - timedelta(days=COST_WINDOW_DAYS))):
        for row in queryset.values("product_id").annotate(qty=Sum("product_quantity"), amount=Sum("amount")):
            if row["qty"]:
                costs[row["product_id"]] = row["amount"] / row["qty"]
    return costs


def supply_unit_costs(business):
    """Costo por unidad de cada insumo segun su ultima compra cargada."""
    from .models import PymeStockMovement

    last_purchase = PymeStockMovement.objects.filter(
        supply=OuterRef("pk"), kind=PymeStockMovement.IN, cost__isnull=False,
        deleted_at__isnull=True, cost__deleted_at__isnull=True, quantity__gt=0,
    ).order_by("-date", "-created_at")
    costs = {}
    for supply in business.supplies.annotate(
        amount=Subquery(last_purchase.values("cost__amount")[:1]), qty=Subquery(last_purchase.values("quantity")[:1]),
    ):
        if supply.qty:
            costs[supply.id] = supply.amount / supply.qty
    return costs


def recipe_breakdown(product, supply_costs, product_costs):
    """Desglose de la receta: costo de cada ingrediente, total por tanda y costo por unidad. None si no tiene receta."""
    lines = list(product.recipe_lines.all())
    if not lines or not product.recipe_yield:
        return None
    rows, total, missing = [], product.recipe_extra_cost or ZERO, False
    for line in lines:
        unit_cost = supply_costs.get(line.supply_id) if line.supply_id else product_costs.get(line.ingredient_id)
        subtotal = unit_cost * line.quantity if unit_cost is not None else None
        missing = missing or subtotal is None
        total += subtotal or ZERO
        rows.append({"line": line, "name": line.name, "unit": line.unit, "quantity": line.quantity,
                     "unit_cost": unit_cost, "subtotal": subtotal})
    return {
        "lines": rows,
        "extra": product.recipe_extra_cost or ZERO,
        "total": total,
        "yield": product.recipe_yield,
        "unit_cost": total / product.recipe_yield,
        "missing": missing,
    }


# ============================================================
# Formas de pago, estado de cuenta de clientes y proveedores
# ============================================================

PAY_METHODS = [("efectivo", "Efectivo"), ("transferencia", "Transferencia"), ("otro", "Otro")]
PAY_LABELS = dict(PAY_METHODS + [("mercadopago", "Mercado Pago"), ("cheque", "Cheque"), ("cuenta", "A cuenta"), ("ajuste", "Ajuste de saldo")])
NO_SUPPLIER = "(Sin proveedor)"


def split_payment(post, total, money_label):
    """Lee forma de pago + monto. Devuelve (method, received). method 'cuenta' = no pago nada."""
    method = post.get("payment_method")
    if method not in dict(PAY_METHODS) and method != "cuenta":
        raise FieldError("Forma de pago: elegi efectivo, transferencia, otro o a cuenta.")
    if method == "cuenta":
        return method, ZERO
    raw = str(post.get("amount_paid") or "").strip()
    received = parse_money(raw, label=money_label, required=False) if raw else total
    return method, received


def split_payments(post, total, money_label="Monto recibido"):
    """Varios medios de pago: listas payment_method[] y amount_paid[]. Devuelve [(metodo, monto)] sin 'a cuenta'.

    Si hay un solo medio (no 'a cuenta') y el monto esta vacio, se toma el total.
    """
    methods = post.getlist("payment_method")
    amounts = post.getlist("amount_paid")
    rows = [(m, amounts[i] if i < len(amounts) else "") for i, m in enumerate(methods)]
    real = [(m, a) for m, a in rows if m != "cuenta"]
    for method, _ in rows:
        if method not in dict(PAY_METHODS) and method != "cuenta":
            raise FieldError("Forma de pago: elegi efectivo, transferencia, otro o a cuenta.")
    parts = []
    for method, raw in real:
        raw = str(raw or "").strip()
        if not raw:
            if len(real) == 1:
                parts.append((method, total))
            continue
        amount = parse_money(raw, label=f"{money_label} ({PAY_LABELS[method].lower()})", required=False)
        if amount > 0:
            parts.append((method, amount))
    return parts


def payment_summary(parts):
    """'Efectivo' / 'Efectivo + Transferencia'."""
    return " + ".join(PAY_LABELS.get(method, method) for method, _ in parts)


def client_statement(business, client):
    """Movimientos de la cuenta del cliente en orden: ventas (contado o a cuenta) y cobros, con saldo acumulado."""
    from .models import PymePayment, PymeSale

    entries = []
    groups = {}
    for sale in PymeSale.objects.filter(business=business, client=client).select_related("product", "order").order_by("date", "id"):
        key = ("order", sale.order_id) if sale.order_id else ("sale", sale.id)
        entry = groups.get(key)
        if entry is None:
            entry = groups[key] = {
                "kind": "sale", "date": sale.date, "order": sale.order, "items": [], "total": ZERO,
                "due": ZERO, "paid": sale.paid, "method": order_method_label(sale.order) if sale.order_id else "",
            }
            entries.append(entry)
        entry["items"].append(f"{sale.product_name or 'Venta'} x{qty_text(sale.quantity)}")
        entry["total"] += sale.total
        if not sale.paid:
            entry["due"] += sale.total
            entry["paid"] = False
    for payment in PymePayment.objects.filter(business=business, client=client).order_by("date", "id"):
        entries.append({"kind": "payment", "date": payment.date, "total": payment.amount, "method": payment.get_method_display(), "notes": payment.notes, "obj": payment})
    entries.sort(key=lambda e: (e["date"], 0 if e["kind"] == "sale" else 1))
    balance = ZERO
    for entry in entries:
        balance += entry["due"] if entry["kind"] == "sale" else -entry["total"]
        entry["balance"] = balance
    totals = {
        "bought": sum((e["total"] for e in entries if e["kind"] == "sale"), ZERO),
        "paid_in": sum((e["total"] for e in entries if e["kind"] == "payment"), ZERO),
        "balance": balance,
        "count": sum(1 for e in entries if e["kind"] == "sale"),
    }
    return list(reversed(entries)), totals


def order_method_label(order):
    parts = [(p.method, p.amount) for p in order.payment_parts.all()]
    if parts:
        return payment_summary(parts)
    return PAY_LABELS.get(order.payment_method, "")


def qty_text(value):
    number = Decimal(value or 0).quantize(Decimal("0.01"))
    text = f"{number:f}".rstrip("0").rstrip(".")
    return text.replace(".", ",")


def supplier_key(name):
    return normalize_name(name).lower() or NO_SUPPLIER.lower()


def supplier_rows(business, period, today):
    """Una fila por proveedor: compras (periodo y total), deuda, pagos y KPIs de utilidad."""
    from .models import PymeCost, PymeSupplierPayment

    rows = {}

    def row(name):
        key = supplier_key(name)
        if key not in rows:
            rows[key] = {
                "name": normalize_name(name) or NO_SUPPLIER, "key": key, "total": ZERO, "period": ZERO, "count": 0,
                "period_count": 0, "unpaid": ZERO, "paid_after": ZERO, "last": None, "resale_amount": ZERO, "resale_reference": ZERO,
            }
        return rows[key]

    period_ids = set(period.apply(PymeCost.objects.filter(business=business)).values_list("id", flat=True))
    avg_costs = product_avg_costs(business, today)
    for cost in PymeCost.objects.filter(business=business).only("id", "supplier", "amount", "date", "paid", "product_id", "product_quantity"):
        r = row(cost.supplier)
        r["total"] += cost.amount
        r["count"] += 1
        if cost.id in period_ids:
            r["period"] += cost.amount
            r["period_count"] += 1
        if not cost.paid:
            r["unpaid"] += cost.amount
        r["last"] = max(r["last"], cost.date) if r["last"] else cost.date
        if cost.product_id and cost.product_quantity and avg_costs.get(cost.product_id):
            r["resale_amount"] += cost.amount
            r["resale_reference"] += cost.product_quantity * avg_costs[cost.product_id]
    for payment in PymeSupplierPayment.objects.filter(business=business):
        row(payment.supplier)["paid_after"] += payment.amount

    period_total = sum((r["period"] for r in rows.values()), ZERO)
    result = []
    for r in rows.values():
        r["debt"] = r["unpaid"] - r["paid_after"]
        r["share"] = (r["period"] / period_total * HUNDRED) if period_total else ZERO
        r["avg"] = r["total"] / r["count"] if r["count"] else ZERO
        r["days_since"] = (today - r["last"]).days if r["last"] else None
        # Precio pagado vs costo promedio de esos productos: negativo = mas barato que el promedio.
        r["price_vs_avg"] = ((r["resale_amount"] / r["resale_reference"] - 1) * HUNDRED) if r["resale_reference"] else None
        result.append(r)
    result.sort(key=lambda r: (-r["debt"], -r["period"], r["name"].lower()))
    totals = {
        "debt": sum((r["debt"] for r in result if r["debt"] > 0), ZERO),
        "period": period_total,
        "suppliers": sum(1 for r in result if r["key"] != NO_SUPPLIER.lower()),
        "with_debt": sum(1 for r in result if r["debt"] > 0),
    }
    return result, totals


def supplier_debt(business, key):
    """Deuda actual con un proveedor (compras no pagadas - pagos y ajustes)."""
    from .models import PymeCost, PymeSupplierPayment

    unpaid = sum((c.amount for c in PymeCost.objects.filter(business=business, paid=False).only("supplier", "amount") if supplier_key(c.supplier) == key), ZERO)
    paid = sum((p.amount for p in PymeSupplierPayment.objects.filter(business=business).only("supplier", "amount") if supplier_key(p.supplier) == key), ZERO)
    return unpaid - paid
