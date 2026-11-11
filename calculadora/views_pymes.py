"""ERP PyMEs: una sola vista para todos los negocios (Naif, Distribuidora Rodriguez, ...).

Acceso: el usuario tiene que ser miembro del negocio (se asigna desde Django Admin) o superusuario.
La logica de calculo vive en pymes_services.py.
"""

import csv
import uuid
from datetime import timedelta
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from . import pymes_services as svc
from .models import (
    BlueDollarRate,
    PersonalBudget,
    PersonalExpenseCategory,
    PersonalWalletMovement,
    PersonalWalletSettings,
    PymeAuditLog,
    PymeBusiness,
    PymeClient,
    PymeCost,
    PymeCostCategory,
    PymeCostItem,
    PymePayment,
    PymeProduct,
    PymeSale,
    PymeStockMovement,
    PymeSupply,
)

# URLs historicas que hay que conservar (links guardados, accesos directos en el celular).
LEGACY_URL_NAMES = {
    "naif": {"erp": "pymes_naif", "wallet": "naif_wallet", "export": "pymes_naif_export"},
    "rodriguez": {"erp": "distribuidora_rodriguez", "wallet": "rodriguez_wallet"},
}

TRASH_DAYS = 30
ZERO = Decimal("0")


def _urls(business):
    names = LEGACY_URL_NAMES.get(business.slug, {})

    def build(kind, generic):
        if names.get(kind):
            return reverse(names[kind])
        return reverse(generic, kwargs={"slug": business.slug})

    return {
        "erp": build("erp", "pyme_erp"),
        "wallet": build("wallet", "pyme_wallet"),
        "export": build("export", "pyme_export"),
    }


def _authorize(request, business, urls):
    """None si el usuario puede usar el ERP; si no, la respuesta a devolver (login o redireccion)."""
    action = request.POST.get("action") if request.method == "POST" else None
    if action == "logout":
        logout(request)
        return redirect(urls["erp"])
    if business.user_can_access(request.user):
        return None
    error = ""
    if action == "login":
        username = request.POST.get("username", "").strip()
        password = request.POST.get("password", "")
        user = authenticate(request, username=username, password=password)
        if user is None and username != username.lower():
            user = authenticate(request, username=username.lower(), password=password)
        if user is not None and business.user_can_access(user):
            login(request, user)
            return redirect(urls["erp"])
        error = "Usuario o contrasena incorrectos."
    return render(request, "calculadora/pymes_erp.html", {
        "business": business, "urls": urls, "is_auth": False, "login_error": error,
    })


# ============================================================
# Altas / bajas / modificaciones
# ============================================================


class _Ctx:
    def __init__(self, request, business, today):
        self.request = request
        self.post = request.POST
        self.business = business
        self.user = request.user
        self.today = today

    def checkbox(self, name):
        return self.post.get(name) == "on"

    def text(self, name, max_length=240):
        return svc.normalize_name(self.post.get(name))[:max_length]


def _client_for(ctx, raw_name):
    name = svc.normalize_name(raw_name)[:120] or "Particular"
    client = ctx.business.clients.filter(name__iexact=name).first()
    if client:
        return client
    try:
        with transaction.atomic():
            return PymeClient.objects.create(business=ctx.business, name=name)
    except IntegrityError:
        return ctx.business.clients.get(name__iexact=name)


def _sale_values(ctx):
    business = ctx.business
    product = None
    product_id = ctx.post.get("product_id")
    if product_id:
        product = get_object_or_404(PymeProduct, pk=product_id, business=business)
    elif business.products.filter(active=True).exists():
        raise svc.FieldError("Producto: elegi un producto.")
    client = _client_for(ctx, ctx.post.get("client"))
    quantity = svc.parse_quantity(ctx.post.get("quantity"), label=f"Cantidad ({business.unit_plural})")
    if str(ctx.post.get("unit_price") or "").strip():
        unit_price = svc.parse_money(ctx.post.get("unit_price"), label="Precio")
    elif client.current_price > 0:
        unit_price = client.current_price
    elif product and product.suggested_price > 0:
        unit_price = product.suggested_price
    else:
        raise svc.FieldError("Precio: es obligatorio (el cliente no tiene precio cargado).")
    return {
        "date": svc.parse_day(ctx.post.get("date"), today=ctx.today),
        "client": client,
        "product": product,
        "quantity": quantity,
        "unit_price": unit_price,
        "paid": ctx.checkbox("paid"),
        "notes": ctx.text("notes"),
    }


def _sale_summary(sale):
    return f"{sale.date:%d/%m} {sale.client.name} {sale.product_name} x{sale.quantity} = ${sale.total:.0f}"


def _cost_values(ctx):
    category = get_object_or_404(PymeCostCategory, pk=ctx.post.get("category_id"), business=ctx.business)
    return {
        "date": svc.parse_day(ctx.post.get("date"), today=ctx.today),
        "category": category,
        "item": ctx.text("item", 120) or "Costo general",
        "supplier": ctx.text("supplier", 120),
        "amount": svc.parse_money(ctx.post.get("amount"), label="Importe", allow_zero=False),
        "paid": ctx.checkbox("paid"),
        "notes": ctx.text("notes"),
    }


def _sync_cost_stock(ctx, cost):
    """Si el costo es compra de un insumo, registra/actualiza la entrada de stock vinculada."""
    supply_id = ctx.post.get("supply_id")
    existing = cost.stock_movements.first()
    if not supply_id:
        if existing:
            existing.soft_delete(ctx.user)
        return
    supply = get_object_or_404(PymeSupply, pk=supply_id, business=ctx.business)
    quantity = svc.parse_quantity(ctx.post.get("supply_quantity"), label=f"Cantidad comprada de {supply.name}")
    if existing:
        existing.supply = supply
        existing.quantity = quantity
        existing.date = cost.date
        existing.save(update_fields=["supply", "quantity", "date"])
    else:
        PymeStockMovement.objects.create(
            business=ctx.business, supply=supply, date=cost.date, kind=PymeStockMovement.IN,
            quantity=quantity, cost=cost, created_by=ctx.user, notes=f"Compra: {cost.item}",
        )


def _act_sale(ctx):
    values = _sale_values(ctx)
    sale = PymeSale.objects.create(business=ctx.business, created_by=ctx.user, **values)
    svc.audit(ctx.business, ctx.user, PymeAuditLog.CREATE, sale, _sale_summary(sale))
    return "Venta guardada.", {"fecha": sale.date}


def _act_sale_update(ctx):
    sale = get_object_or_404(PymeSale, pk=ctx.post.get("sale_id"), business=ctx.business)
    for key, value in _sale_values(ctx).items():
        setattr(sale, key, value)
    sale.save()
    svc.audit(ctx.business, ctx.user, PymeAuditLog.UPDATE, sale, _sale_summary(sale))
    return "Venta actualizada.", {"fecha": sale.date}


def _act_sale_delete(ctx):
    sale = get_object_or_404(PymeSale, pk=ctx.post.get("sale_id"), business=ctx.business)
    sale.soft_delete(ctx.user)
    svc.audit(ctx.business, ctx.user, PymeAuditLog.DELETE, sale, _sale_summary(sale))
    return "Venta enviada a la papelera (se puede restaurar).", {}


def _act_cost(ctx):
    cost = PymeCost.objects.create(business=ctx.business, created_by=ctx.user, **_cost_values(ctx))
    _sync_cost_stock(ctx, cost)
    svc.audit(ctx.business, ctx.user, PymeAuditLog.CREATE, cost, f"{cost.date:%d/%m} {cost.item} ${cost.amount:.0f}")
    return "Costo guardado.", {"fecha": cost.date}


def _act_cost_update(ctx):
    cost = get_object_or_404(PymeCost, pk=ctx.post.get("cost_id"), business=ctx.business)
    for key, value in _cost_values(ctx).items():
        setattr(cost, key, value)
    cost.save()
    _sync_cost_stock(ctx, cost)
    svc.audit(ctx.business, ctx.user, PymeAuditLog.UPDATE, cost, f"{cost.date:%d/%m} {cost.item} ${cost.amount:.0f}")
    return "Costo actualizado.", {"fecha": cost.date}


def _act_cost_delete(ctx):
    cost = get_object_or_404(PymeCost, pk=ctx.post.get("cost_id"), business=ctx.business)
    cost.soft_delete(ctx.user)
    for movement in cost.stock_movements.all():
        movement.soft_delete(ctx.user)
    svc.audit(ctx.business, ctx.user, PymeAuditLog.DELETE, cost, f"{cost.date:%d/%m} {cost.item} ${cost.amount:.0f}")
    return "Costo enviado a la papelera (se puede restaurar).", {}


def _act_product(ctx):
    name = ctx.text("product_name", 120)
    if not name:
        raise svc.FieldError("Nombre del producto: es obligatorio.")
    price = svc.parse_money(ctx.post.get("suggested_price"), label="Precio sugerido", required=False)
    PymeProduct.objects.create(
        business=ctx.business, code=f"p-{uuid.uuid4().hex[:10]}", name=name,
        suggested_price=price, counts_as_unit=ctx.checkbox("counts_as_unit"),
    )
    return "Producto agregado.", {}


def _act_client(ctx):
    if not ctx.text("client_name"):
        raise svc.FieldError("Nombre del cliente: es obligatorio.")
    client = _client_for(ctx, ctx.post.get("client_name"))
    price = svc.parse_money(ctx.post.get("current_price"), label="Precio actual", required=False)
    if price > 0:
        client.current_price = price
        client.save(update_fields=["current_price"])
    return "Cliente agregado.", {}


def _act_client_update(ctx):
    client = get_object_or_404(PymeClient, pk=ctx.post.get("client_id"), business=ctx.business)
    client.current_price = svc.parse_money(ctx.post.get("current_price"), label="Precio actual", required=False)
    client.active = ctx.checkbox("active")
    new_name = ctx.text("client_name", 120)
    if new_name and new_name != client.name:
        if ctx.business.clients.filter(name__iexact=new_name).exclude(pk=client.pk).exists():
            raise svc.FieldError(f"Ya existe un cliente llamado '{new_name}'.")
        client.name = new_name
    client.save(update_fields=["current_price", "active", "name"])
    return "Cliente actualizado.", {"tab": "clientes"}


def _act_cost_type(ctx):
    category_name = ctx.text("category_name", 80).upper()
    item_name = ctx.text("item_name", 120).upper()
    if not category_name:
        raise svc.FieldError("Rubro: es obligatorio.")
    category, _ = PymeCostCategory.objects.get_or_create(
        business=ctx.business, name=category_name,
        defaults={"cost_type": ctx.post.get("cost_type") if ctx.post.get("cost_type") in {"variable", "fixed"} else "variable"},
    )
    if item_name:
        PymeCostItem.objects.get_or_create(category=category, name=item_name)
    return "Tipo de costo agregado.", {}


def _act_category_metrics_toggle(ctx):
    category = get_object_or_404(PymeCostCategory, pk=ctx.post.get("category_id"), business=ctx.business)
    category.show_in_metrics = not category.show_in_metrics
    category.save(update_fields=["show_in_metrics"])
    return "Vista del rubro actualizada.", {"tab": "metricas"}


def _act_category_type_toggle(ctx):
    category = get_object_or_404(PymeCostCategory, pk=ctx.post.get("category_id"), business=ctx.business)
    category.cost_type = PymeCostCategory.FIXED if category.cost_type == PymeCostCategory.VARIABLE else PymeCostCategory.VARIABLE
    category.save(update_fields=["cost_type"])
    return f"{category.name} ahora es costo {'fijo' if category.cost_type == 'fixed' else 'variable'}.", {"tab": "metricas"}


def _act_payment(ctx):
    name = svc.normalize_name(ctx.post.get("client"))
    client = ctx.business.clients.filter(name__iexact=name).first() if name else None
    if not client:
        raise svc.FieldError(f"Cliente: '{name}' no existe. Elegilo de la lista.")
    method = ctx.post.get("method")
    if method not in dict(PymePayment.METHOD_CHOICES):
        method = "efectivo"
    payment = PymePayment.objects.create(
        business=ctx.business, client=client, created_by=ctx.user, method=method,
        date=svc.parse_day(ctx.post.get("date"), today=ctx.today),
        amount=svc.parse_money(ctx.post.get("amount"), label="Importe cobrado", allow_zero=False),
        notes=ctx.text("notes"),
    )
    svc.audit(ctx.business, ctx.user, PymeAuditLog.CREATE, payment, f"Cobro {client.name} ${payment.amount:.0f}")
    return f"Cobro de {client.name} registrado.", {"tab": "cuenta"}


def _act_payment_delete(ctx):
    payment = get_object_or_404(PymePayment, pk=ctx.post.get("payment_id"), business=ctx.business)
    payment.soft_delete(ctx.user)
    svc.audit(ctx.business, ctx.user, PymeAuditLog.DELETE, payment, f"Cobro {payment.client.name} ${payment.amount:.0f}")
    return "Cobro enviado a la papelera.", {"tab": "cuenta"}


def _act_supply(ctx):
    name = ctx.text("supply_name", 120)
    if not name:
        raise svc.FieldError("Nombre del insumo: es obligatorio.")
    if ctx.business.supplies.filter(name__iexact=name).exists():
        raise svc.FieldError(f"Ya existe el insumo '{name}'.")
    unit = ctx.post.get("unit") if ctx.post.get("unit") in dict(PymeSupply.UNIT_CHOICES) else "kg"
    PymeSupply.objects.create(
        business=ctx.business, name=name, unit=unit,
        min_stock=svc.parse_quantity(ctx.post.get("min_stock") or "0", label="Stock minimo", allow_zero=True),
    )
    return f"Insumo {name} agregado.", {"tab": "insumos"}


def _act_supply_update(ctx):
    supply = get_object_or_404(PymeSupply, pk=ctx.post.get("supply_id"), business=ctx.business)
    supply.min_stock = svc.parse_quantity(ctx.post.get("min_stock") or "0", label="Stock minimo", allow_zero=True)
    supply.active = ctx.checkbox("active")
    supply.save(update_fields=["min_stock", "active"])
    return f"{supply.name} actualizado.", {"tab": "insumos"}


def _act_stock(ctx):
    supply = get_object_or_404(PymeSupply, pk=ctx.post.get("supply_id"), business=ctx.business)
    kind = ctx.post.get("kind")
    day = svc.parse_day(ctx.post.get("date"), today=ctx.today)
    if kind == "count":
        counted = svc.parse_quantity(ctx.post.get("quantity"), label="Cantidad contada", allow_zero=True)
        difference = counted - svc.current_stock(supply)
        if difference == 0:
            return f"{supply.name}: el conteo coincide con el sistema.", {"tab": "insumos"}
        kind, quantity = PymeStockMovement.ADJUST, difference
    elif kind in (PymeStockMovement.IN, PymeStockMovement.OUT):
        quantity = svc.parse_quantity(ctx.post.get("quantity"), label="Cantidad")
    else:
        raise svc.FieldError("Tipo de movimiento invalido.")
    movement = PymeStockMovement.objects.create(
        business=ctx.business, supply=supply, date=day, kind=kind, quantity=quantity,
        notes=ctx.text("notes"), created_by=ctx.user,
    )
    svc.audit(ctx.business, ctx.user, PymeAuditLog.CREATE, movement, f"{movement.get_kind_display()} {supply.name} {quantity}")
    return "Movimiento de stock guardado.", {"tab": "insumos"}


def _act_stock_delete(ctx):
    movement = get_object_or_404(PymeStockMovement, pk=ctx.post.get("movement_id"), business=ctx.business)
    movement.soft_delete(ctx.user)
    svc.audit(ctx.business, ctx.user, PymeAuditLog.DELETE, movement, f"{movement.get_kind_display()} {movement.supply.name}")
    return "Movimiento enviado a la papelera.", {"tab": "insumos"}


RESTORABLE = {"sale": PymeSale, "cost": PymeCost, "payment": PymePayment, "stock": PymeStockMovement}


def _act_restore(ctx):
    model = RESTORABLE.get(ctx.post.get("kind"))
    if not model:
        raise svc.FieldError("No se puede restaurar ese elemento.")
    instance = get_object_or_404(model.all_objects, pk=ctx.post.get("object_id"), business=ctx.business, deleted_at__isnull=False)
    instance.restore()
    if model is PymeCost:
        for movement in PymeStockMovement.all_objects.filter(cost=instance, deleted_at__isnull=False):
            movement.restore()
    svc.audit(ctx.business, ctx.user, PymeAuditLog.RESTORE, instance, str(instance))
    return "Restaurado.", {}


ACTIONS = {
    "sale": _act_sale,
    "sale_update": _act_sale_update,
    "sale_delete": _act_sale_delete,
    "cost": _act_cost,
    "cost_update": _act_cost_update,
    "cost_delete": _act_cost_delete,
    "product": _act_product,
    "client": _act_client,
    "client_update": _act_client_update,
    "cost_type": _act_cost_type,
    "cost_category_metrics_toggle": _act_category_metrics_toggle,
    "cost_category_type_toggle": _act_category_type_toggle,
    "payment": _act_payment,
    "payment_delete": _act_payment_delete,
    "supply": _act_supply,
    "supply_update": _act_supply_update,
    "stock": _act_stock,
    "stock_delete": _act_stock_delete,
    "restore": _act_restore,
}


def _redirect_back(urls, request, params):
    query = {}
    fecha = params.get("fecha") or request.POST.get("return_fecha")
    if fecha:
        query["fecha"] = fecha.isoformat() if hasattr(fecha, "isoformat") else fecha
    tab = params.get("tab") or request.POST.get("return_tab")
    if tab:
        query["tab"] = tab
    suffix = "&".join(f"{key}={value}" for key, value in query.items())
    return redirect(f"{urls['erp']}?{suffix}" if suffix else urls["erp"])


# ============================================================
# Vista principal
# ============================================================


def pyme_erp(request, slug):
    business = get_object_or_404(PymeBusiness, slug=slug)
    urls = _urls(business)
    denied = _authorize(request, business, urls)
    if denied:
        return denied
    today = timezone.localdate()

    if request.method == "POST":
        handler = ACTIONS.get(request.POST.get("action"))
        if not handler:
            return redirect(urls["erp"])
        ctx = _Ctx(request, business, today)
        try:
            with transaction.atomic():
                message, params = handler(ctx)
        except svc.FieldError as error:
            messages.error(request, str(error))
            return _redirect_back(urls, request, {})
        messages.success(request, message)
        return _redirect_back(urls, request, params)

    return render(request, "calculadora/pymes_erp.html", _erp_context(request, business, urls, today))


def _erp_context(request, business, urls, today):
    selected_date = svc.safe_day(request.GET.get("fecha"), default=today)

    session_key = f"pyme_currency_{business.slug}"
    if request.GET.get("moneda") in {"ARS", "USD"}:
        request.session[session_key] = request.GET["moneda"]
    money = svc.Money.load(request.session.get(session_key, "ARS"))

    period = svc.resolve_period(request.GET, today=today, reference_day=selected_date)
    sales_rows, cost_rows = svc.load_period_rows(business, period)
    totals = svc.summarize(sales_rows, cost_rows, money)
    previous_period = period.previous()
    previous_totals = svc.summarize(*svc.load_period_rows(business, previous_period), money)
    charts = svc.build_charts(period, sales_rows, cost_rows, money)

    day_sales = list(business.sales.filter(date=selected_date).select_related("client", "product")[:80])
    day_costs = list(business.costs.filter(date=selected_date).select_related("category").prefetch_related("stock_movements")[:80])

    categories = list(business.cost_categories.filter(active=True).order_by("name"))
    category_items = {str(category.id): set() for category in categories}
    for item in PymeCostItem.objects.filter(category__business=business, active=True).values("category_id", "name"):
        category_items.setdefault(str(item["category_id"]), set()).add(item["name"])
    for category_id, item in business.costs.values_list("category_id", "item").distinct():
        category_items.setdefault(str(category_id), set()).add(item)

    receivable_rows, receivable_totals = svc.receivables(business, today)
    supplies = svc.supply_levels(business)
    trash_since = timezone.now() - timedelta(days=TRASH_DAYS)
    trash = []
    for kind, model, related in (
        ("sale", PymeSale, ("client", "product")),
        ("cost", PymeCost, ("category",)),
        ("payment", PymePayment, ("client",)),
        ("stock", PymeStockMovement, ("supply",)),
    ):
        for obj in model.all_objects.filter(business=business, deleted_at__gte=trash_since, deleted_by__isnull=False).select_related(*related).order_by("-deleted_at")[:10]:
            trash.append({"kind": kind, "obj": obj, "deleted_at": obj.deleted_at})
    trash.sort(key=lambda row: row["deleted_at"], reverse=True)

    years = {d.year for d in business.sales.dates("date", "year")} | {d.year for d in business.costs.dates("date", "year")} | {today.year}
    products = list(business.products.filter(active=True).order_by("name"))
    active_clients = list(business.clients.filter(active=True).order_by("name").values_list("name", flat=True))

    return {
        "business": business,
        "urls": urls,
        "is_auth": True,
        "today": today,
        "selected_date": selected_date,
        "money": money,
        "period": period,
        "previous_period": previous_period,
        "available_years": sorted(years, reverse=True),
        "months": svc.MONTHS,
        "totals": totals,
        "compare": svc.comparison(totals, previous_totals),
        "charts": charts,
        "clients": svc.client_rows(business, sales_rows, money, totals["variable_cost_per_unit"]),
        "receivables": receivable_rows,
        "receivable_totals": receivable_totals,
        "payment_methods": PymePayment.METHOD_CHOICES,
        "recent_payments": business.payments.select_related("client")[:10],
        "supplies": supplies,
        "low_supplies": [row for row in supplies if row["low"] or row["empty"]],
        "supply_units": PymeSupply.UNIT_CHOICES,
        "all_supplies": business.supplies.order_by("-active", "name"),
        "recent_stock": business.stock_movements.select_related("supply")[:12],
        "trash": trash[:15],
        "products": products,
        "product_prices_json": svc.product_price_hints(business),
        "client_prices_json": {
            name: str(price) for name, price in business.clients.filter(active=True, current_price__gt=0).values_list("name", "current_price")
        },
        "client_suggestions": active_clients,
        "cost_categories": categories,
        "all_cost_categories": business.cost_categories.filter(active=True).order_by("cost_type", "name"),
        "cost_category_items_json": {key: sorted(values) for key, values in category_items.items()},
        "day_sales": day_sales,
        "day_costs": day_costs,
        "day_sales_total": sum((sale.total for sale in day_sales), ZERO),
        "day_costs_total": sum((cost.amount for cost in day_costs), ZERO),
        "recent_sales": business.sales.select_related("client", "product")[:5],
        "recent_costs": business.costs.select_related("category").prefetch_related("stock_movements")[:5],
    }


def pyme_export(request, slug):
    business = get_object_or_404(PymeBusiness, slug=slug)
    urls = _urls(business)
    if not business.user_can_access(request.user):
        return redirect(urls["erp"])
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{business.slug}_export.csv"'
    writer = csv.writer(response)
    writer.writerow(["tipo", "fecha", "cliente/proveedor", "rubro", "producto/item", "cantidad", "precio", "total", "pagado", "notas"])
    for sale in business.sales.select_related("client", "product").order_by("-date", "-created_at"):
        writer.writerow(["venta", sale.date, sale.client.name, "", sale.product_name, sale.quantity, sale.unit_price, sale.total, "si" if sale.paid else "no", sale.notes])
    for cost in business.costs.select_related("category").order_by("-date", "-created_at"):
        writer.writerow(["costo", cost.date, cost.supplier, cost.category.name, cost.item, "", "", cost.amount, "si" if cost.paid else "no", cost.notes])
    return response


# ============================================================
# Billetera personal (una por negocio)
# ============================================================

WALLET_DEFAULT_CATEGORIES = [
    ("Alimentacion", "#22a06b"), ("Vivienda", "#f04438"), ("Transporte", "#0e7490"), ("Salud", "#c026d3"),
    ("Educacion", "#7c3aed"), ("Familia", "#ea580c"), ("Viajes", "#0284c7"), ("Entretenimiento", "#db2777"),
    ("Indumentaria", "#475569"), ("Tecnologia", "#4f46e5"), ("Servicios", "#ca8a04"), ("Impuestos", "#b91c1c"),
    ("Inversiones", "#087443"), ("Ahorro", "#15803d"), ("Otros", "#776b5e"),
]


def _wallet_setup(business):
    settings_obj, _ = PersonalWalletSettings.objects.get_or_create(business=business)
    if not business.wallet_categories.exists():
        PersonalExpenseCategory.objects.bulk_create([
            PersonalExpenseCategory(business=business, name=name, color=color) for name, color in WALLET_DEFAULT_CATEGORIES
        ])
    return settings_obj


def _wallet_period(request, today):
    try:
        year = int(request.GET.get("anio") or today.year)
    except (TypeError, ValueError):
        year = today.year
    try:
        month = min(max(int(request.GET.get("mes") or today.month), 1), 12)
    except (TypeError, ValueError):
        month = today.month
    period_range = request.GET.get("rango") or "month"
    if period_range == "7d":
        return year, month, period_range, today - timedelta(days=6), today
    if period_range == "30d":
        return year, month, period_range, today - timedelta(days=29), today
    if period_range == "ytd":
        return today.year, month, period_range, today.replace(month=1, day=1), today
    start = today.replace(year=year, month=month, day=1)
    end = svc.add_months(start, 1) - timedelta(days=1)
    return year, month, "month", start, end


def pyme_wallet(request, slug):
    business = get_object_or_404(PymeBusiness, slug=slug)
    urls = _urls(business)
    if not business.user_can_access(request.user):
        return redirect(urls["erp"])

    today = timezone.localdate()
    wallet_settings = _wallet_setup(business)
    year, month, period_range, period_start, period_end = _wallet_period(request, today)

    def back(tab="panel"):
        return redirect(f"{urls['wallet']}?tab={tab}&anio={year}&mes={month}&rango={period_range}")

    if request.method == "POST":
        action = request.POST.get("action")
        post = request.POST
        try:
            if action == "currency":
                if post.get("display_currency") in {"ARS", "USD"}:
                    wallet_settings.display_currency = post["display_currency"]
                    wallet_settings.save(update_fields=["display_currency", "updated_at"])
                return back(post.get("return_tab") or "panel")
            if action == "category":
                name = svc.normalize_name(post.get("category_name"))[:80]
                if name:
                    PersonalExpenseCategory.objects.get_or_create(
                        business=business, name=name, defaults={"color": post.get("color", "").strip() or "#776b5e"},
                    )
                    messages.success(request, "Categoria agregada.")
                return back("config")
            if action == "category_toggle":
                category = get_object_or_404(PersonalExpenseCategory, pk=post.get("category_id"), business=business)
                category.active = not category.active
                category.save(update_fields=["active"])
                return back("config")
            if action in {"expense", "income", "movement_update"}:
                category_id = post.get("category_id")
                category = get_object_or_404(PersonalExpenseCategory, pk=category_id, business=business) if category_id else None
                values = {
                    "date": svc.parse_day(post.get("date"), today=today),
                    "category": category,
                    "description": svc.normalize_name(post.get("description"))[:180],
                    "amount": svc.parse_money(post.get("amount"), label="Monto", allow_zero=False),
                    "payment_method": svc.normalize_name(post.get("payment_method"))[:80],
                    "notes": svc.normalize_name(post.get("notes"))[:240],
                }
                if action == "movement_update":
                    movement = get_object_or_404(PersonalWalletMovement, pk=post.get("movement_id"), business=business)
                    if post.get("kind") in {"expense", "income"}:
                        movement.kind = post["kind"]
                    for key, value in values.items():
                        setattr(movement, key, value)
                    movement.save()
                    messages.success(request, "Movimiento actualizado.")
                    return back("historial")
                PersonalWalletMovement.objects.create(
                    business=business, created_by=request.user,
                    kind=PersonalWalletMovement.EXPENSE if action == "expense" else PersonalWalletMovement.INCOME,
                    **values,
                )
                messages.success(request, "Movimiento guardado.")
                return back("panel")
            if action == "movement_delete":
                get_object_or_404(PersonalWalletMovement, pk=post.get("movement_id"), business=business).delete()
                messages.success(request, "Movimiento eliminado.")
                return back("historial")
            if action == "budget":
                category = get_object_or_404(PersonalExpenseCategory, pk=post.get("category_id"), business=business)
                PersonalBudget.objects.update_or_create(
                    category=category, year=year, month=month,
                    defaults={"amount": svc.parse_money(post.get("amount"), label="Presupuesto")},
                )
                return back("config")
        except svc.FieldError as error:
            messages.error(request, str(error))
            return back(post.get("return_tab") or "panel")
        return back()

    currency = wallet_settings.display_currency
    rates = list(BlueDollarRate.objects.filter(sell__gt=0, date__lte=period_end).order_by("date").values_list("date", "sell")) if currency == "USD" else []
    money = svc.Money(currency, rates)

    def show(value, day=None):
        return money(value or ZERO, day or period_end)

    categories = list(business.wallet_categories.all())
    active_categories = [category for category in categories if category.active]
    movements_qs = business.wallet_movements.filter(date__gte=period_start, date__lte=period_end)
    expenses_qs = movements_qs.filter(kind=PersonalWalletMovement.EXPENSE)

    business_profit = ZERO
    for row in business.sales.filter(date__gte=period_start, date__lte=period_end).values("date").annotate(total=Sum("total")):
        business_profit += money(row["total"], row["date"])
    for row in business.costs.filter(date__gte=period_start, date__lte=period_end).values("date").annotate(total=Sum("amount")):
        business_profit -= money(row["total"], row["date"])

    expenses_total = ZERO
    incomes_total = ZERO
    daily_map = {}
    for movement in movements_qs:
        value = money(movement.amount, movement.date)
        row = daily_map.setdefault(movement.date, {"expenses": ZERO, "incomes": ZERO})
        if movement.kind == PersonalWalletMovement.EXPENSE:
            expenses_total += value
            row["expenses"] += value
        else:
            incomes_total += value
            row["incomes"] += value
    available_total = incomes_total + business_profit
    balance = available_total - expenses_total
    investment_suggestion = max(available_total, ZERO) * wallet_settings.investment_suggestion_percent / Decimal("100")

    category_totals = list(expenses_qs.values("category__name", "category__color").annotate(total=Sum("amount")).order_by("-total"))
    max_category = max([row["total"] for row in category_totals] + [Decimal("1")])
    expense_bars = [{
        "name": row["category__name"] or "Sin categoria",
        "color": row["category__color"] or "#f31313",
        "total": show(row["total"]),
        "percent": int(row["total"] / max_category * 100),
    } for row in category_totals]

    daily_rows = [{
        "label": day.strftime("%d/%m"),
        "expenses": values["expenses"], "incomes": values["incomes"],
        "net": values["incomes"] - values["expenses"],
    } for day, values in sorted(daily_map.items())]

    history_date = svc.safe_day(request.GET.get("hist_fecha"), default=None)
    history_qs = business.wallet_movements.select_related("category")
    if history_date:
        history_qs = history_qs.filter(date=history_date)
    history_page = Paginator(history_qs, 10).get_page(request.GET.get("page") or 1)
    movement_rows = list(history_page.object_list)
    for movement in movement_rows:
        movement.display_amount = money(movement.amount, movement.date)

    budget_map = {b.category_id: b for b in PersonalBudget.objects.filter(category__business=business, year=year, month=month)}
    spent_map = {row["category_id"]: row["total"] or ZERO for row in expenses_qs.values("category_id").annotate(total=Sum("amount"))}
    budget_rows = []
    for category in active_categories:
        amount = budget_map[category.id].amount if category.id in budget_map else ZERO
        spent = spent_map.get(category.id, ZERO)
        budget_rows.append({
            "category": category, "amount": show(amount), "spent": show(spent),
            "percent": min(int(spent / amount * 100) if amount else 0, 140),
        })

    years = sorted(
        {d.year for d in business.wallet_movements.dates("date", "year")} | {d.year for d in business.sales.dates("date", "year")} | {today.year},
        reverse=True,
    )
    return render(request, "calculadora/pymes_wallet.html", {
        "business": business,
        "urls": urls,
        "today": today,
        "settings": wallet_settings,
        "currency": money.currency,
        "currency_symbol": money.symbol,
        "currency_warning": money.missing_rates,
        "selected_year": year,
        "selected_month": month,
        "period_range": period_range,
        "period_start": period_start,
        "period_end": period_end,
        "history_date": history_date,
        "history_page": history_page,
        "history_query_base": (
            f"tab=historial&anio={year}&mes={month}&rango={period_range}"
            + (f"&hist_fecha={history_date.isoformat()}" if history_date else "")
        ),
        "years": years,
        "months": svc.MONTHS,
        "categories": categories,
        "active_categories": active_categories,
        "movements": movement_rows,
        "expenses_total": expenses_total,
        "incomes_total": incomes_total,
        "business_profit": business_profit,
        "available_total": available_total,
        "balance": balance,
        "investment_suggestion": investment_suggestion,
        "expense_bars": expense_bars,
        "daily_rows": daily_rows[-18:],
        "budget_rows": budget_rows,
    })
