"""ERP PyMEs: una sola vista para todos los negocios (Naif, Distribuidora Rodriguez, ...).

Acceso: el usuario tiene que ser miembro del negocio (se asigna desde Django Admin) o superusuario.
La logica de calculo vive en pymes_services.py.
"""

import csv
import re
import uuid
from datetime import timedelta
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.db import IntegrityError, transaction
from django.db.models import Count, Q, Sum
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme

from . import pymes_assistant
from . import pymes_catalog
from . import pymes_services as svc
from .models import (
    PymeAuditLog,
    PymeBusiness,
    PymeClient,
    PymeCost,
    PymeCostCategory,
    PymeCostItem,
    PymeAnnouncement,
    PymeOrder,
    PymeOrderPayment,
    PymePayment,
    PymeProduct,
    PymeProductAdjustment,
    PymeProduction,
    PymeRecipeLine,
    PymeSale,
    PymeStockMovement,
    PymeSupplierPayment,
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
        "brand": reverse("pyme_brand", kwargs={"slug": business.slug}),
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
        error = "Usuario o contraseña incorrectos."
    return render(request, "calculadora/pymes_erp.html", {
        "business": business, "urls": urls, "is_auth": False, "login_error": error,
    })


READONLY_MESSAGE = "Tu usuario es de solo lectura: podés ver todo, pero no cargar, editar ni borrar."


def _readonly_block(request, business, redirect_to):
    """Si es un POST de un usuario de solo lectura, lo rechaza (devuelve la redireccion); si no, None."""
    if request.method != "POST" or request.POST.get("action") in ("login", "logout", "announcement_seen"):
        return None
    if business.user_can_edit(request.user):
        return None
    messages.error(request, READONLY_MESSAGE)
    return redirect(redirect_to)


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
        raise svc.FieldError("Producto: elegí un producto.")
    client = _client_for(ctx, ctx.post.get("client"))
    quantity = svc.parse_quantity(ctx.post.get("quantity"), label=f"Cantidad ({business.unit_plural})")
    if str(ctx.post.get("unit_price") or "").strip():
        unit_price = svc.parse_money(ctx.post.get("unit_price"), label="Precio")
    elif client.current_price > 0:
        unit_price = client.current_price
    elif product and product.price_for(client) > 0:
        unit_price = product.price_for(client)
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


def _next_order_number(business):
    PymeBusiness.objects.select_for_update().filter(pk=business.pk).first()
    last = PymeOrder.all_objects.filter(business=business).order_by("-number").values_list("number", flat=True).first()
    return (last or 0) + 1


def _order_lines(ctx, client):
    """Lee las lineas del pedido (producto, cantidad, precio). Ignora filas sin cantidad."""
    business = ctx.business
    products = ctx.post.getlist("line_product")
    quantities = ctx.post.getlist("line_qty")
    prices = ctx.post.getlist("line_price")
    lines = []
    for index, raw_qty in enumerate(quantities):
        if not str(raw_qty or "").strip():
            continue
        product_id = products[index] if index < len(products) else ""
        product = get_object_or_404(PymeProduct, pk=product_id, business=business) if product_id else None
        if product is None and business.products.filter(active=True).exists():
            raise svc.FieldError(f"Producto {index + 1}: elegí un producto.")
        label = product.name if product else f"linea {index + 1}"
        quantity = svc.parse_quantity(raw_qty, label=f"Cantidad de {label}")
        raw_price = prices[index] if index < len(prices) else ""
        if str(raw_price or "").strip():
            unit_price = svc.parse_money(raw_price, label=f"Precio de {label}")
        elif client.current_price > 0:
            unit_price = client.current_price
        elif product and product.price_for(client) > 0:
            unit_price = product.price_for(client)
        else:
            raise svc.FieldError(f"Precio de {label}: es obligatorio (no tiene precio cargado).")
        lines.append((product, quantity, unit_price))
    if not lines:
        raise svc.FieldError("Pedido: cargá al menos un producto con su cantidad.")
    return lines


def _act_order(ctx):
    client = _client_for(ctx, ctx.post.get("client"))
    lines = _order_lines(ctx, client)
    day = svc.parse_day(ctx.post.get("date"), today=ctx.today)
    notes = ctx.text("notes")
    total = sum((quantity * unit_price for _, quantity, unit_price in lines), ZERO)
    if "payment_method" in ctx.post:
        parts = svc.split_payments(ctx.post, total)
    else:  # compatibilidad: formularios viejos con el tilde "Cobrado"
        parts = [("efectivo", total)] if ctx.checkbox("paid") else []
    received = sum((amount for _, amount in parts), ZERO)
    paid = received >= total
    method = parts[0][0] if len(parts) == 1 else ("mixto" if parts else "cuenta")
    order = PymeOrder.objects.create(
        business=ctx.business, number=_next_order_number(ctx.business), date=day,
        client=client, paid=paid, notes=notes, created_by=ctx.user,
        payment_method="" if method == "cuenta" else method, amount_received=min(received, total),
    )
    for part_method, amount in parts:
        if paid:
            PymeOrderPayment.objects.create(order=order, method=part_method, amount=amount)
        else:
            PymePayment.objects.create(
                business=ctx.business, client=client, date=day, amount=amount, method=part_method,
                notes=f"Entrega pedido N° {order.number}", created_by=ctx.user,
            )
    for product, quantity, unit_price in lines:
        sale = PymeSale.objects.create(
            business=ctx.business, created_by=ctx.user, order=order, date=day, client=client,
            product=product, quantity=quantity, unit_price=unit_price, paid=paid, notes=notes,
        )
        svc.audit(ctx.business, ctx.user, PymeAuditLog.CREATE, sale, f"Pedido {order.number}: {_sale_summary(sale)}")
    count = len(lines)
    if paid:
        status = f"cobrado en {svc.payment_summary(parts).lower()}"
        if received > total:
            status += f" (vuelto {svc.money_text(received - total)})"
    elif received > 0:
        status = f"recibido {svc.money_text(received)}, quedan {svc.money_text(total - received)} en cuenta corriente"
    else:
        status = f"{svc.money_text(total)} a cuenta corriente"
    return f"Pedido N° {order.number} guardado ({count} producto{'s' if count != 1 else ''}): {status}.", {"fecha": day, "pedido": order.id}


def _act_order_delete(ctx):
    order = get_object_or_404(PymeOrder, pk=ctx.post.get("order_id"), business=ctx.business)
    for sale in order.lines.all():
        sale.soft_delete(ctx.user)
        svc.audit(ctx.business, ctx.user, PymeAuditLog.DELETE, sale, f"Pedido {order.number}: {_sale_summary(sale)}")
    order.soft_delete(ctx.user)
    return f"Pedido N° {order.number} enviado a la papelera (sus ventas se pueden restaurar).", {}


def _kind(raw, default=PymeProduct.OWN):
    return raw if raw in dict(PymeProduct.KIND_CHOICES) else default


def _act_product_update(ctx):
    product = get_object_or_404(PymeProduct, pk=ctx.post.get("product_id"), business=ctx.business)
    product.kind = _kind(ctx.post.get("kind"), product.kind)
    product.sale_unit = _unit(ctx.post.get("sale_unit") or product.sale_unit)
    if "suggested_price" in ctx.post:
        product.suggested_price = svc.parse_money(ctx.post.get("suggested_price"), label="Precio minorista", required=False)
    if "wholesale_price" in ctx.post:
        product.wholesale_price = svc.parse_money(ctx.post.get("wholesale_price"), label="Precio mayorista", required=False)
    product.save(update_fields=["kind", "sale_unit", "suggested_price", "wholesale_price"])
    return f"{product.name} actualizado.", {"tab": "productos"}


def _act_product_adjust(ctx):
    product = get_object_or_404(PymeProduct, pk=ctx.post.get("product_id"), business=ctx.business, kind=PymeProduct.RESALE)
    reason = ctx.post.get("reason") if ctx.post.get("reason") in dict(PymeProductAdjustment.REASON_CHOICES) else "merma"
    day = svc.parse_day(ctx.post.get("date"), today=ctx.today)
    if reason == "conteo":
        counted = svc.parse_quantity(ctx.post.get("quantity"), label="Cantidad contada", allow_zero=True)
        quantity = counted - svc.product_stock(product)
        if quantity == 0:
            return f"{product.name}: el conteo coincide con el sistema.", {"tab": "productos"}
    else:
        quantity = svc.parse_quantity(ctx.post.get("quantity"), label="Cantidad")
        if reason not in PymeProductAdjustment.ADDING_REASONS:
            quantity = -quantity
    adjustment = PymeProductAdjustment.objects.create(
        business=ctx.business, product=product, date=day, quantity=quantity, reason=reason,
        notes=ctx.text("notes"), created_by=ctx.user,
    )
    svc.audit(ctx.business, ctx.user, PymeAuditLog.CREATE, adjustment, f"Ajuste {product.name} {quantity}")
    return f"Stock de {product.name} ajustado ({quantity.normalize():+f}).", {"tab": "productos"}


def _act_product_adjust_delete(ctx):
    adjustment = get_object_or_404(PymeProductAdjustment, pk=ctx.post.get("adjustment_id"), business=ctx.business)
    adjustment.soft_delete(ctx.user)
    svc.audit(ctx.business, ctx.user, PymeAuditLog.DELETE, adjustment, f"Ajuste {adjustment.product.name} {adjustment.quantity}")
    return "Ajuste borrado.", {"tab": "productos"}


def _purchase_category(business, supply=None):
    """Rubro para una compra: reventa -> MERCADERIA REVENTA; insumo -> el rubro de su ultima compra o MATERIA PRIMA."""
    if supply is not None:
        last = PymeCost.objects.filter(business=business, stock_movements__supply=supply).order_by("-date", "-id").first()
        if last:
            return last.category
        name = "MATERIA PRIMA"
    else:
        name = "MERCADERIA REVENTA"
    category, _ = PymeCostCategory.objects.get_or_create(business=business, name=name, defaults={"cost_type": PymeCostCategory.VARIABLE})
    return category


STOCK_CATEGORY_HINTS = ("MATERIA", "PACKAGING", "INSUMO", "DESCARTABLE", "ENVASE", "EMPAQUE")


def _stock_by_default(category):
    """Rubros cuyos articulos conviene llevar como insumo con stock (materia prima, packaging...)."""
    return any(hint in category.name.upper() for hint in STOCK_CATEGORY_HINTS)


def _act_purchase(ctx):
    """Compra: mercaderia de reventa, un insumo o cualquier articulo de un rubro. Crea el costo y, si corresponde, suma stock."""
    raw = ctx.post.get("purchase_item") or ""
    kind, _, rest = raw.partition(":")
    product = supply = category = None
    if kind == "p":
        product = get_object_or_404(PymeProduct, pk=rest, business=ctx.business, kind=PymeProduct.RESALE)
        label, unit = product.name, ("kg" if product.sale_unit == "kg" else ctx.business.unit_plural)
    elif kind == "s":
        supply = get_object_or_404(PymeSupply, pk=rest, business=ctx.business)
        label, unit = supply.name, supply.get_unit_display()
    elif kind == "c":
        category_id, _, item = rest.partition(":")
        category = get_object_or_404(PymeCostCategory, pk=category_id, business=ctx.business)
        label = ctx.text("new_item", 120) if item == "__new__" else svc.normalize_name(item)[:120]
        if not label:
            raise svc.FieldError("Compra: escribí qué compraste.")
        PymeCostItem.objects.get_or_create(category=category, name=label.upper())
        if ctx.checkbox("track_stock"):
            supply = ctx.business.supplies.filter(name__iexact=label).first()
            if supply is None:
                unit_code = ctx.post.get("unit") if ctx.post.get("unit") in dict(PymeSupply.UNIT_CHOICES) else "kg"
                supply = PymeSupply.objects.create(business=ctx.business, name=label.capitalize(), unit=unit_code)
            elif not supply.active:
                supply.active = True
                supply.save(update_fields=["active"])
            unit = supply.get_unit_display()
        else:
            unit = "un."
    else:
        raise svc.FieldError("Compra: elegí qué compraste.")

    raw_qty = str(ctx.post.get("quantity") or "").strip()
    if kind == "c" and supply is None and not raw_qty:
        quantity = Decimal("1")  # gasto sin stock: la cantidad es opcional
    else:
        quantity = svc.parse_quantity(raw_qty, label=f"Cantidad de {label} ({unit})")
    amount = svc.parse_money(ctx.post.get("amount"), label="Importe total", allow_zero=False)
    supplier_name = ctx.text("supplier", 120)
    day = svc.parse_day(ctx.post.get("date"), today=ctx.today)
    if "payment_method" in ctx.post:
        method, paid_now = svc.split_payment(ctx.post, amount, "Monto pagado")
    else:
        method, paid_now = ("efectivo", amount) if ctx.checkbox("paid") else ("cuenta", ZERO)
    fully_paid = paid_now >= amount
    if not fully_paid and not supplier_name:
        raise svc.FieldError("Proveedor: cargalo para registrar lo que quedó debiendo.")
    cost = PymeCost.objects.create(
        business=ctx.business, created_by=ctx.user, date=day,
        category=category or _purchase_category(ctx.business, supply),
        item=label.upper()[:120],
        supplier=supplier_name,
        amount=amount,
        paid=fully_paid,
        payment_method="" if method == "cuenta" else method,
        notes=ctx.text("notes"),
    )
    if not fully_paid and paid_now > 0:
        PymeSupplierPayment.objects.create(
            business=ctx.business, supplier=supplier_name, date=day, amount=paid_now, method=method,
            notes=f"Entrega compra {cost.item}", created_by=ctx.user,
        )
    if product is not None:
        cost.product, cost.product_quantity = product, quantity
        cost.save(update_fields=["product", "product_quantity"])
    elif supply is not None:
        PymeStockMovement.objects.create(
            business=ctx.business, supply=supply, date=cost.date, kind=PymeStockMovement.IN,
            quantity=quantity, cost=cost, created_by=ctx.user, notes=f"Compra: {cost.item}",
        )
    svc.audit(ctx.business, ctx.user, PymeAuditLog.CREATE, cost, f"Compra {label} {quantity} ${cost.amount:.0f}")
    debt = "" if fully_paid else f" Quedó debiendo {svc.money_text(amount - paid_now)} a {supplier_name}."
    if product is None and supply is None and quantity == 1:
        return f"Compra guardada: {label} por {svc.money_text(amount)} ({cost.category.name}).{debt}", {"fecha": cost.date}
    stock = " Sumó al stock de insumos." if supply is not None and kind == "c" else ""
    return f"Compra guardada: {quantity.normalize():f} {unit} de {label} a {svc.money_text(amount / quantity)} c/u.{stock}{debt}", {"fecha": cost.date}


def _act_production(ctx):
    """Registra una tanda producida y descuenta los ingredientes de la receta (insumos y productos de reventa)."""
    product = get_object_or_404(
        PymeProduct.objects.prefetch_related("recipe_lines__supply", "recipe_lines__ingredient"),
        pk=ctx.post.get("product_id"), business=ctx.business, kind=PymeProduct.OWN,
    )
    lines = list(product.recipe_lines.all())
    if not lines or not product.recipe_yield:
        raise svc.FieldError(f"{product.name}: primero cargá su receta (Productos → Receta).")
    unit = "kg" if product.sale_unit == "kg" else ctx.business.unit_plural
    quantity = svc.parse_quantity(ctx.post.get("quantity"), label=f"Cantidad producida de {product.name} ({unit})")
    recipe = svc.recipe_breakdown(product, svc.supply_unit_costs(ctx.business), svc.product_avg_costs(ctx.business, ctx.today))
    production = PymeProduction.objects.create(
        business=ctx.business, product=product, quantity=quantity, created_by=ctx.user,
        date=svc.parse_day(ctx.post.get("date"), today=ctx.today), notes=ctx.text("notes"),
        unit_cost=(recipe["unit_cost"] if recipe and not recipe["missing"] else ZERO).quantize(Decimal("0.01")),
    )
    factor = quantity / product.recipe_yield
    for line in lines:
        used = (line.quantity * factor).quantize(Decimal("0.001"))
        if line.supply_id:
            PymeStockMovement.objects.create(
                business=ctx.business, supply=line.supply, date=production.date, kind=PymeStockMovement.OUT,
                quantity=used, production=production, created_by=ctx.user, notes=f"Producción: {product.name}",
            )
        else:
            PymeProductAdjustment.objects.create(
                business=ctx.business, product=line.ingredient, date=production.date, quantity=-used,
                reason="produccion", production=production, created_by=ctx.user, notes=f"Producción: {product.name}",
            )
    svc.audit(ctx.business, ctx.user, PymeAuditLog.CREATE, production, f"Produccion {product.name} {quantity}")
    return f"Producción guardada: {quantity.normalize():f} {unit} de {product.name}. Se descontaron los ingredientes.", {"fecha": production.date}


def _act_production_delete(ctx):
    production = get_object_or_404(PymeProduction, pk=ctx.post.get("production_id"), business=ctx.business)
    for movement in production.supply_movements.all():
        movement.soft_delete(ctx.user)
    for adjustment in production.product_adjustments.all():
        adjustment.soft_delete(ctx.user)
    production.soft_delete(ctx.user)
    svc.audit(ctx.business, ctx.user, PymeAuditLog.DELETE, production, f"Produccion {production.product.name} {production.quantity}")
    return "Producción borrada: los ingredientes volvieron al stock.", {}


def _act_supplier_payment(ctx):
    supplier = ctx.text("supplier", 120)
    if not supplier:
        raise svc.FieldError("Proveedor: es obligatorio.")
    method = ctx.post.get("method") if ctx.post.get("method") in dict(svc.PAY_METHODS) else "efectivo"
    payment = PymeSupplierPayment.objects.create(
        business=ctx.business, supplier=supplier, method=method, created_by=ctx.user,
        date=svc.parse_day(ctx.post.get("date"), today=ctx.today),
        amount=svc.parse_money(ctx.post.get("amount"), label="Importe pagado", allow_zero=False),
        notes=ctx.text("notes"),
    )
    svc.audit(ctx.business, ctx.user, PymeAuditLog.CREATE, payment, f"Pago a {supplier} ${payment.amount:.0f}")
    return f"Pago a {supplier} registrado.", {"tab": "proveedores"}


def _supplier_log(ctx, summary, data):
    PymeAuditLog.objects.create(
        business=ctx.business, user=ctx.user if ctx.user.is_authenticated else None,
        action=PymeAuditLog.UPDATE, model_name="Proveedor", object_id=0, summary=summary[:240], data=data,
    )


def _act_supplier_rename(ctx):
    """Cambia el nombre del proveedor en todas sus compras y pagos (queda en el registro de cambios)."""
    old_key = svc.supplier_key(ctx.post.get("old_name"))
    new_name = ctx.text("new_name", 120)
    if not new_name:
        raise svc.FieldError("Nombre del proveedor: es obligatorio.")
    if old_key == svc.NO_SUPPLIER.lower():
        raise svc.FieldError("Las compras sin proveedor no se pueden renombrar desde acá: editá cada compra.")
    costs = [c for c in PymeCost.all_objects.filter(business=ctx.business).only("id", "supplier") if svc.supplier_key(c.supplier) == old_key]
    payments = [p for p in PymeSupplierPayment.all_objects.filter(business=ctx.business).only("id", "supplier") if svc.supplier_key(p.supplier) == old_key]
    if not costs and not payments:
        raise svc.FieldError("No encontré ese proveedor.")
    old_name = (costs or payments)[0].supplier
    PymeCost.all_objects.filter(id__in=[c.id for c in costs]).update(supplier=new_name)
    PymeSupplierPayment.all_objects.filter(id__in=[p.id for p in payments]).update(supplier=new_name)
    _supplier_log(ctx, f"Proveedor renombrado: {old_name} -> {new_name}", {"from": old_name, "to": new_name, "costs": len(costs), "payments": len(payments)})
    return f"Proveedor renombrado: {old_name} → {new_name} ({len(costs)} compra{'s' if len(costs) != 1 else ''}).", {"tab": "proveedores"}


def _act_supplier_balance(ctx):
    """Actualiza el saldo con un proveedor registrando un ajuste (positivo baja la deuda, negativo la sube)."""
    name = ctx.text("supplier", 120)
    key = svc.supplier_key(name)
    raw = str(ctx.post.get("new_balance") or "").strip().replace("$", "")
    negative = raw.startswith("-")
    new_balance = svc.parse_money(raw.lstrip("-"), label="Saldo nuevo", required=False)
    if negative:
        new_balance = -new_balance
    current = svc.supplier_debt(ctx.business, key)
    difference = current - new_balance
    if difference == 0:
        return f"El saldo con {name} ya era {svc.money_text(current)}.", {"tab": "proveedores"}
    payment = PymeSupplierPayment.objects.create(
        business=ctx.business, supplier=name, date=ctx.today, amount=difference, method="ajuste", created_by=ctx.user,
        notes=f"Ajuste de saldo: de {svc.money_text(current)} a {svc.money_text(new_balance)}",
    )
    svc.audit(ctx.business, ctx.user, PymeAuditLog.CREATE, payment, f"Ajuste saldo {name}: {current:.0f} -> {new_balance:.0f}")
    return f"Saldo con {name} actualizado a {svc.money_text(new_balance)} (quedó registrado como ajuste).", {"tab": "proveedores"}


def _act_supplier_payment_delete(ctx):
    payment = get_object_or_404(PymeSupplierPayment, pk=ctx.post.get("payment_id"), business=ctx.business)
    payment.soft_delete(ctx.user)
    svc.audit(ctx.business, ctx.user, PymeAuditLog.DELETE, payment, f"Pago a {payment.supplier} ${payment.amount:.0f}")
    return "Pago a proveedor borrado.", {"tab": "proveedores"}


def _act_site_settings(ctx):
    business = ctx.business
    business.web_enabled = ctx.checkbox("web_enabled")
    business.web_show_prices = ctx.checkbox("web_show_prices")
    business.web_description = (ctx.post.get("web_description") or "").strip()[:1500]
    business.web_delivery_text = ctx.text("web_delivery_text", 200)
    business.instagram = ctx.text("instagram", 60).lstrip("@").replace(" ", "")
    business.whatsapp_phone = svc.normalize_phone(ctx.post.get("whatsapp_phone"))
    business.save(update_fields=["web_enabled", "web_show_prices", "web_description", "web_delivery_text", "instagram", "whatsapp_phone"])
    return ("Página web publicada." if business.web_enabled else "Configuración de la web guardada (todavía no publicada)."), {"tab": "web"}


def _act_announcement_seen(ctx):
    announcement = get_object_or_404(PymeAnnouncement, pk=ctx.post.get("announcement_id"))
    announcement.seen_by.add(ctx.user)
    return "", {}


def _pending_announcement(business, user):
    from django.db.models import Q as _Q

    return (
        PymeAnnouncement.objects.filter(_Q(business=business) | _Q(business__isnull=True), active=True)
        .exclude(seen_by=user).order_by("created_at").first()
    )


def _act_wa_settings(ctx):
    ctx.business.wa_payment_info = (ctx.post.get("wa_payment_info") or "").strip()[:1000]
    ctx.business.wa_offer_message = (ctx.post.get("wa_offer_message") or "").strip()[:1500]
    ctx.business.save(update_fields=["wa_payment_info", "wa_offer_message"])
    return "Mensajes de WhatsApp guardados.", {"tab": "clientes"}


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


def _sync_cost_product(ctx, cost):
    """Si el costo es compra de un producto de reventa, guarda cual y cuanto (suma stock y define su costo)."""
    product_id = ctx.post.get("resale_product_id")
    if not product_id:
        if cost.product_id:
            cost.product, cost.product_quantity = None, ZERO
            cost.save(update_fields=["product", "product_quantity"])
        return
    product = get_object_or_404(PymeProduct, pk=product_id, business=ctx.business, kind=PymeProduct.RESALE)
    unit = "kg" if product.sale_unit == "kg" else ctx.business.unit_plural
    cost.product = product
    cost.product_quantity = svc.parse_quantity(ctx.post.get("resale_quantity"), label=f"Cantidad comprada de {product.name} ({unit})")
    cost.save(update_fields=["product", "product_quantity"])


def _act_cost(ctx):
    cost = PymeCost.objects.create(business=ctx.business, created_by=ctx.user, **_cost_values(ctx))
    _sync_cost_stock(ctx, cost)
    _sync_cost_product(ctx, cost)
    svc.audit(ctx.business, ctx.user, PymeAuditLog.CREATE, cost, f"{cost.date:%d/%m} {cost.item} ${cost.amount:.0f}")
    return "Costo guardado.", {"fecha": cost.date}


def _act_cost_update(ctx):
    cost = get_object_or_404(PymeCost, pk=ctx.post.get("cost_id"), business=ctx.business)
    for key, value in _cost_values(ctx).items():
        setattr(cost, key, value)
    cost.save()
    _sync_cost_stock(ctx, cost)
    _sync_cost_product(ctx, cost)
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
    price = svc.parse_money(ctx.post.get("suggested_price"), label="Precio minorista", required=False)
    wholesale = svc.parse_money(ctx.post.get("wholesale_price"), label="Precio mayorista", required=False)
    PymeProduct.objects.create(
        business=ctx.business, code=f"p-{uuid.uuid4().hex[:10]}", name=name,
        suggested_price=price, wholesale_price=wholesale, sale_unit=_unit(ctx.post.get("sale_unit")),
        kind=_kind(ctx.post.get("kind")), counts_as_unit=ctx.checkbox("counts_as_unit"),
    )
    return "Producto agregado.", {}


def _unit(raw):
    return raw if raw in dict(PymeProduct.UNIT_CHOICES) else "u"


def _price_list(raw, default=PymeClient.RETAIL):
    return raw if raw in dict(PymeClient.PRICE_LIST_CHOICES) else default


def _act_client(ctx):
    if not ctx.text("client_name"):
        raise svc.FieldError("Nombre del cliente: es obligatorio.")
    client = _client_for(ctx, ctx.post.get("client_name"))
    price = svc.parse_money(ctx.post.get("current_price"), label="Precio actual", required=False)
    if price > 0:
        client.current_price = price
    client.price_list = _price_list(ctx.post.get("price_list"), client.price_list)
    if "phone" in ctx.post:
        client.phone = svc.normalize_phone(ctx.post.get("phone"))
    client.save(update_fields=["current_price", "price_list", "phone"])
    return "Cliente agregado.", {}


def _act_client_update(ctx):
    client = get_object_or_404(PymeClient, pk=ctx.post.get("client_id"), business=ctx.business)
    client.current_price = svc.parse_money(ctx.post.get("current_price"), label="Precio actual", required=False)
    client.active = ctx.checkbox("active")
    client.price_list = _price_list(ctx.post.get("price_list"), client.price_list)
    if "phone" in ctx.post:
        client.phone = svc.normalize_phone(ctx.post.get("phone"))
    new_name = ctx.text("client_name", 120)
    if new_name and new_name != client.name:
        if ctx.business.clients.filter(name__iexact=new_name).exclude(pk=client.pk).exists():
            raise svc.FieldError(f"Ya existe un cliente llamado '{new_name}'.")
        client.name = new_name
    client.save(update_fields=["current_price", "active", "name", "price_list", "phone"])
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
        min_stock=svc.parse_quantity(ctx.post.get("min_stock") or "0", label="Stock mínimo", allow_zero=True),
    )
    return f"Insumo {name} agregado.", {"tab": "insumos"}


def _act_supply_update(ctx):
    supply = get_object_or_404(PymeSupply, pk=ctx.post.get("supply_id"), business=ctx.business)
    supply.min_stock = svc.parse_quantity(ctx.post.get("min_stock") or "0", label="Stock mínimo", allow_zero=True)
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
        raise svc.FieldError("Tipo de movimiento inválido.")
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


def _act_purge(ctx):
    """Elimina para siempre un elemento que ya esta en la papelera."""
    model = RESTORABLE.get(ctx.post.get("kind"))
    if not model:
        raise svc.FieldError("No se puede eliminar ese elemento.")
    instance = get_object_or_404(model.all_objects, pk=ctx.post.get("object_id"), business=ctx.business, deleted_at__isnull=False)
    summary = str(instance)
    if model is PymeCost:
        PymeStockMovement.all_objects.filter(cost=instance).delete()
    svc.audit(ctx.business, ctx.user, PymeAuditLog.DELETE, instance, f"Eliminado definitivo: {summary}")
    instance.delete()
    return "Eliminado definitivamente.", {}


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
    "order": _act_order,
    "order_delete": _act_order_delete,
    "wa_settings": _act_wa_settings,
    "supplier_payment": _act_supplier_payment,
    "supplier_payment_delete": _act_supplier_payment_delete,
    "supplier_rename": _act_supplier_rename,
    "supplier_balance": _act_supplier_balance,
    "site_settings": _act_site_settings,
    "announcement_seen": _act_announcement_seen,
    "purge": _act_purge,
    "purchase": _act_purchase,
    "production": _act_production,
    "production_delete": _act_production_delete,
    "product_update": _act_product_update,
    "product_adjust": _act_product_adjust,
    "product_adjust_delete": _act_product_adjust_delete,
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
    return_url = request.POST.get("return_url")
    if return_url and return_url.startswith("/") and url_has_allowed_host_and_scheme(return_url, allowed_hosts={request.get_host()}):
        return redirect(return_url)
    query = {}
    fecha = params.get("fecha") or request.POST.get("return_fecha")
    if fecha:
        query["fecha"] = fecha.isoformat() if hasattr(fecha, "isoformat") else fecha
    tab = params.get("tab") or request.POST.get("return_tab")
    if tab:
        query["tab"] = tab
    if params.get("pedido"):
        query["pedido"] = params["pedido"]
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
    blocked = _readonly_block(request, business, urls["erp"])
    if blocked:
        return blocked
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
        if message:
            messages.success(request, message)
        return _redirect_back(urls, request, params)

    if not business.onboarding_done:
        return redirect(urls["brand"])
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
    for row in receivable_rows:
        if row["balance"] > 0:
            row["wa_link"] = svc.whatsapp_link(row["phone"], svc.collection_message(business, row["name"], row["balance"]))
    client_rows = svc.client_rows(business, sales_rows, money, totals["variable_cost_per_unit"])
    balances = {row["client_id"]: row["balance"] for row in receivable_rows}
    for row in client_rows:
        row["balance"] = balances.get(row["id"], ZERO)
        row["collect_text"] = svc.collection_message(business, row["name"], row["balance"]) if row["balance"] > 0 else ""
        row["phone_display"] = svc.format_phone(row["phone"])
        offer = svc.offer_message(business, row["name"])
        row["offer_text"] = offer
        row["wa_offer_link"] = svc.whatsapp_link(row["phone"], offer) if offer else ""
    product_rows = svc.product_margins(business, period, today)
    listed_names = {n.lower() for n in business.products.filter(kind=PymeProduct.RESALE, active=True).values_list("name", flat=True)}
    listed_names |= {n.lower() for n in business.supplies.filter(active=True).values_list("name", flat=True)}
    supplier_list, supplier_totals = svc.supplier_rows(business, period, today)
    last_order = None
    if request.GET.get("pedido", "").isdigit():
        last_order = business.orders.filter(pk=int(request.GET["pedido"])).select_related("client").first()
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
    # El mas vendido de los ultimos 90 dias queda primero (es el que aparece elegido al cargar una venta).
    recent_sales = Count("sales", filter=Q(sales__deleted_at__isnull=True, sales__date__gte=today - timedelta(days=90)))
    products = list(business.products.filter(active=True).annotate(recent_sales=recent_sales).order_by("-counts_as_unit", "-recent_sales", "name"))
    active_clients = list(business.clients.filter(active=True).order_by("name").values_list("name", flat=True))

    return {
        "business": business,
        "urls": urls,
        "is_auth": True,
        "can_edit": business.user_can_edit(request.user),
        "assistant_data": pymes_assistant.page_data(business, urls),
        "assistant_enabled": pymes_assistant.is_configured(),
        "assistant_page": "erp",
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
        "clients": client_rows,
        "last_order": last_order,
        "announcement": _pending_announcement(business, request.user),
        "product_rows": product_rows,
        "product_chart_json": [
            {"label": row["product"].name, "value": float(row["gross_profit"]), "unit": row["unit"]}
            for row in sorted(product_rows, key=lambda r: -(r["gross_profit"] or 0)) if row["gross_profit"] is not None and row["qty"]
        ][:10],
        "mixed_units": len({p.sale_unit for p in products if p.counts_as_unit}) > 1,
        "resale_gross_profit": sum((row["gross_profit"] for row in product_rows if row["resale"] and row["gross_profit"] is not None), ZERO),
        "resale_products": [p for p in products if p.kind == PymeProduct.RESALE],
        "kind_choices": PymeProduct.KIND_CHOICES,
        "adjust_reasons": PymeProductAdjustment.REASON_CHOICES,
        "recent_adjustments": business.product_adjustments.select_related("product")[:10],
        "purchase_supplies": business.supplies.filter(active=True).order_by("name"),
        "purchase_categories": [
            {"category": category, "items": sorted(i for i in category_items.get(str(category.id), set()) if i.lower() not in listed_names), "stock": _stock_by_default(category)}
            for category in categories
        ],
        "own_products_with_recipe": [p for p in products if p.kind == PymeProduct.OWN and p.recipe_yield > 0 and p.counts_as_unit],
        "recent_productions": business.productions.select_related("product")[:8],
        "pay_methods": svc.PAY_METHODS,
        "suppliers": supplier_list,
        "supplier_totals": supplier_totals,
        "supplier_names": sorted({r["name"] for r in supplier_list if r["key"] != svc.NO_SUPPLIER.lower()}, key=str.lower),
        "recent_supplier_payments": business.supplier_payments.all()[:25],
        "pay_labels": svc.PAY_LABELS,
        "client_phones_json": {c.name: c.phone for c in business.clients.filter(active=True).exclude(phone="")},
        "site_url": request.build_absolute_uri(reverse("pyme_site", kwargs={"slug": business.slug})),
        "adding_reasons": PymeProductAdjustment.ADDING_REASONS,
        "accounting": {
            "month_start": svc.month_start(today),
            "prev_start": svc.add_months(svc.month_start(today), -1),
            "prev_end": svc.month_start(today) - timedelta(days=1),
            "year_start": today.replace(month=1, day=1),
        },
        "recent_orders": business.orders.select_related("client").annotate(total=Sum("lines__total", filter=Q(lines__deleted_at__isnull=True)))[:6],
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
        "client_lists_json": {
            name: price_list for name, price_list in business.clients.filter(active=True).values_list("name", "price_list")
        },
        "product_lists_json": {
            str(p.id): {"minorista": str(p.suggested_price) if p.suggested_price else "", "mayorista": str(p.wholesale_price) if p.wholesale_price else "", "unit": p.get_sale_unit_display()}
            for p in products
        },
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
# Mi marca: asistente de bienvenida (logo + colores, productos, precios)
# ============================================================

BRAND_STEPS = [("marca", "Logo y colores"), ("productos", "Productos"), ("precios", "Precios")]
HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
LOGO_DATA = re.compile(r"^data:image/(png|jpeg|webp);base64,[A-Za-z0-9+/=]+$")
LOGO_MAX_CHARS = 600_000  # ~450 KB; el navegador lo achica a 400 px antes de subirlo.
COLOR_FIELDS = ("color_primary", "color_primary_dark", "color_accent", "color_accent_soft")


def _step_url(urls, step):
    return f"{urls['brand']}?paso={step}"


def _save_brand(request, business):
    post = request.POST
    colors = {}
    for field in COLOR_FIELDS:
        value = (post.get(field) or "").strip()
        if not HEX_COLOR.match(value):
            raise svc.FieldError("Colores: elegí los cuatro colores de la paleta.")
        colors[field] = value.lower()
    for field, value in colors.items():
        setattr(business, field, value)
    fields = list(COLOR_FIELDS)
    if post.get("logo_remove") == "1":
        business.logo_data = ""
        fields.append("logo_data")
    elif post.get("logo_data"):
        logo = post["logo_data"].strip()
        if len(logo) > LOGO_MAX_CHARS or not LOGO_DATA.match(logo):
            raise svc.FieldError("Logo: subí una imagen PNG, JPG o WEBP.")
        business.logo_data = logo
        fields.append("logo_data")
    business.save(update_fields=fields)


def _save_products(request, business):
    """Activa lo tildado (creando lo que falte) y desactiva lo destildado. No borra: las ventas viejas quedan."""
    units = pymes_catalog.lookup()
    kinds = pymes_catalog.kind_lookup()
    picked = {}
    for raw in request.POST.getlist("pick"):
        name = svc.normalize_name(raw)[:120]
        if name:
            picked[name.lower()] = (name, units.get(name.lower(), "u"))
    for line in (request.POST.get("custom") or "").splitlines():
        name = svc.normalize_name(line)[:120]
        if name and name.lower() not in picked:
            picked[name.lower()] = (name, "u")
    if not picked:
        raise svc.FieldError("Productos: elegí al menos uno.")

    existing = {product.name.lower(): product for product in business.products.all()}
    for key, (name, unit) in picked.items():
        product = existing.get(key)
        if product is None:
            PymeProduct.objects.create(
                business=business, code=f"p-{uuid.uuid4().hex[:10]}", name=name, sale_unit=unit,
                kind=kinds.get(key, PymeProduct.OWN),
            )
        elif not product.active:
            product.active = True
            product.save(update_fields=["active"])
    for key, product in existing.items():
        # Los cargos que no son mercaderia (envio) no se listan en el catalogo: no se tocan.
        if key not in picked and product.active and product.counts_as_unit:
            product.active = False
            product.save(update_fields=["active"])


def _save_prices(request, business):
    post = request.POST
    for product in business.products.filter(active=True):
        prefix = f"p{product.id}_"
        if f"{prefix}unit" not in post:
            continue
        product.sale_unit = _unit(post.get(f"{prefix}unit"))
        product.kind = _kind(post.get(f"{prefix}kind"), product.kind)
        product.suggested_price = svc.parse_money(post.get(f"{prefix}retail"), label=f"{product.name} minorista", required=False)
        product.wholesale_price = svc.parse_money(post.get(f"{prefix}wholesale"), label=f"{product.name} mayorista", required=False)
        product.save(update_fields=["sale_unit", "kind", "suggested_price", "wholesale_price"])


def pyme_brand(request, slug):
    business = get_object_or_404(PymeBusiness, slug=slug)
    urls = _urls(business)
    if not business.user_can_access(request.user):
        return redirect(urls["erp"])
    step_keys = [key for key, _ in BRAND_STEPS]
    step = request.GET.get("paso") if request.GET.get("paso") in step_keys else "marca"
    blocked = _readonly_block(request, business, _step_url(urls, step))
    if blocked:
        return blocked

    if request.method == "POST":
        action = request.POST.get("action")
        savers = {"marca": _save_brand, "productos": _save_products, "precios": _save_prices}
        if action not in savers:
            return redirect(_step_url(urls, step))
        try:
            with transaction.atomic():
                savers[action](request, business)
        except svc.FieldError as error:
            messages.error(request, str(error))
            return redirect(_step_url(urls, action))
        position = step_keys.index(action)
        if position + 1 < len(step_keys):
            messages.success(request, "Guardado.")
            return redirect(_step_url(urls, step_keys[position + 1]))
        if not business.onboarding_done:
            business.onboarding_done = True
            business.save(update_fields=["onboarding_done"])
            messages.success(request, "¡Listo! Tu ERP ya está configurado. Podés volver a 'Mi marca' cuando quieras.")
        else:
            messages.success(request, "Precios actualizados.")
        return redirect(urls["erp"])

    context = {"business": business, "urls": urls, "steps": BRAND_STEPS, "step": step, "first_time": not business.onboarding_done,
               "can_edit": business.user_can_edit(request.user)}
    if step == "productos":
        active = {name.lower() for name in business.products.filter(active=True, counts_as_unit=True).values_list("name", flat=True)}
        catalog_names = pymes_catalog.catalog_names()
        context["catalog"] = [
            (group, [{"name": name, "unit": unit, "checked": name.lower() in active} for name, unit in items])
            for group, items in pymes_catalog.CATALOG
        ]
        context["own_products"] = [
            {"name": product.name, "unit": product.get_sale_unit_display(), "checked": product.active}
            for product in business.products.filter(counts_as_unit=True).order_by("name")
            if product.name.lower() not in catalog_names
        ]
        context["picked_count"] = len(active)
    elif step == "precios":
        context["products"] = business.products.filter(active=True).order_by("-counts_as_unit", "name")
        context["unit_choices"] = PymeProduct.UNIT_CHOICES
        context["kind_choices"] = PymeProduct.KIND_CHOICES
    return render(request, "calculadora/pymes_brand.html", context)


# ============================================================
# Comprobante de pedido (JPG para WhatsApp)
# ============================================================


def pyme_order(request, slug, order_id):
    business = get_object_or_404(PymeBusiness, slug=slug)
    urls = _urls(business)
    if not business.user_can_access(request.user):
        return redirect(urls["erp"])
    order = get_object_or_404(PymeOrder.objects.select_related("client"), pk=order_id, business=business)
    lines = list(order.lines.select_related("product").order_by("id"))
    total = sum((line.total for line in lines), ZERO)
    phone = order.client.phone
    return render(request, "calculadora/pymes_order.html", {
        "business": business,
        "urls": urls,
        "order": order,
        "lines": lines,
        "total": total,
        "wa_link": svc.whatsapp_link(phone, svc.order_message(business, order, total)),
        "phone_display": svc.format_phone(phone),
    })


# ============================================================
# Receta de un producto propio
# ============================================================


def _save_recipe(request, business, product):
    post = request.POST
    product.recipe_yield = svc.parse_quantity(post.get("recipe_yield"), label="Rinde")
    product.recipe_extra_cost = svc.parse_money(post.get("recipe_extra_cost"), label="Otros gastos por tanda", required=False)
    lines = []
    for raw_item, raw_qty in zip(post.getlist("ing_item"), post.getlist("ing_qty")):
        if not raw_item and not str(raw_qty or "").strip():
            continue
        kind, _, item_id = (raw_item or "").partition(":")
        if kind == "s":
            supply, ingredient = get_object_or_404(PymeSupply, pk=item_id, business=business), None
        elif kind == "p":
            supply, ingredient = None, get_object_or_404(PymeProduct, pk=item_id, business=business, kind=PymeProduct.RESALE)
        else:
            raise svc.FieldError("Receta: elegí el ingrediente de cada fila.")
        name = supply.name if supply else ingredient.name
        lines.append((supply, ingredient, svc.parse_quantity(raw_qty, label=f"Cantidad de {name}")))
    if not lines:
        raise svc.FieldError("Receta: cargá al menos un ingrediente.")
    product.save(update_fields=["recipe_yield", "recipe_extra_cost"])
    product.recipe_lines.all().delete()
    PymeRecipeLine.objects.bulk_create([
        PymeRecipeLine(product=product, supply=supply, ingredient=ingredient, quantity=quantity)
        for supply, ingredient, quantity in lines
    ])


def pyme_recipe(request, slug, product_id):
    business = get_object_or_404(PymeBusiness, slug=slug)
    urls = _urls(business)
    if not business.user_can_access(request.user):
        return redirect(urls["erp"])
    product = get_object_or_404(PymeProduct, pk=product_id, business=business, kind=PymeProduct.OWN)
    here = reverse("pyme_recipe", kwargs={"slug": slug, "product_id": product.id})
    blocked = _readonly_block(request, business, here)
    if blocked:
        return blocked
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            with transaction.atomic():
                if action == "recipe_save":
                    _save_recipe(request, business, product)
                    messages.success(request, f"Receta de {product.name} guardada.")
                elif action == "supply_new":
                    name = svc.normalize_name(request.POST.get("supply_name"))[:120]
                    if not name:
                        raise svc.FieldError("Nombre del insumo: es obligatorio.")
                    unit = request.POST.get("unit") if request.POST.get("unit") in dict(PymeSupply.UNIT_CHOICES) else "kg"
                    if not business.supplies.filter(name__iexact=name).exists():
                        PymeSupply.objects.create(business=business, name=name, unit=unit)
                    messages.success(request, f"Insumo {name} agregado. Ya lo podés usar en la receta.")
        except svc.FieldError as error:
            messages.error(request, str(error))
        return redirect(here)

    today = timezone.localdate()
    recipe = svc.recipe_breakdown(product, svc.supply_unit_costs(business), svc.product_avg_costs(business, today))
    price = product.suggested_price
    unit_label = "kg" if product.sale_unit == "kg" else business.unit_short
    return render(request, "calculadora/pymes_recipe.html", {
        "business": business,
        "urls": urls,
        "product": product,
        "unit_label": unit_label,
        "recipe": recipe,
        "lines": list(product.recipe_lines.select_related("supply", "ingredient")),
        "supplies": business.supplies.filter(active=True).order_by("name"),
        "resale_products": business.products.filter(active=True, kind=PymeProduct.RESALE).order_by("name"),
        "supply_units": PymeSupply.UNIT_CHOICES,
        "can_edit": business.user_can_edit(request.user),
        "margin": (price - recipe["unit_cost"]) if recipe and not recipe["missing"] and price else None,
        "margin_pct": ((price - recipe["unit_cost"]) / price * 100) if recipe and not recipe["missing"] and price else None,
    })


# ============================================================
# Estado de cuenta de un cliente
# ============================================================


def pyme_client(request, slug, client_id):
    business = get_object_or_404(PymeBusiness, slug=slug)
    urls = _urls(business)
    if not business.user_can_access(request.user):
        return redirect(urls["erp"])
    client = get_object_or_404(PymeClient, pk=client_id, business=business)
    entries, totals = svc.client_statement(business, client)
    wa_link = ""
    if totals["balance"] > 0:
        wa_link = svc.whatsapp_link(client.phone, svc.collection_message(business, client.name, totals["balance"]))
    return render(request, "calculadora/pymes_client.html", {
        "business": business, "urls": urls, "client": client, "entries": entries, "totals": totals,
        "wa_link": wa_link, "phone_display": svc.format_phone(client.phone),
    })


# ============================================================
# Pagina web publica del negocio
# ============================================================


def pyme_site(request, slug):
    business = get_object_or_404(PymeBusiness, slug=slug, active=True)
    preview = business.user_can_access(request.user)
    if not business.web_enabled and not preview:
        raise Http404("Pagina no publicada")
    # Pagina comercial simple: presentacion del servicio. El boton de WhatsApp todavia no hace nada.
    return render(request, "calculadora/pymes_site.html", {
        "business": business,
        "preview": preview and not business.web_enabled,
    })


# ============================================================
# Contadora: Excel con ventas, compras, gastos, cobros y pagos
# ============================================================


def pyme_accounting(request, slug):
    from . import pymes_accounting

    business = get_object_or_404(PymeBusiness, slug=slug)
    urls = _urls(business)
    if not business.user_can_access(request.user):
        return redirect(urls["erp"])
    today = timezone.localdate()
    start = svc.safe_day(request.GET.get("desde"), default=svc.month_start(today))
    end = svc.safe_day(request.GET.get("hasta"), default=today)
    if start > end:
        start, end = end, start
    content = pymes_accounting.build_workbook(business, start, end)
    response = HttpResponse(content, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = f'attachment; filename="{business.slug}_contadora_{start:%Y-%m-%d}_a_{end:%Y-%m-%d}.xlsx"'
    return response
