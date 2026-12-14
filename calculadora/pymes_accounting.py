"""Exportacion para la contadora: un Excel con ventas, compras y gastos, cobros y pagos de un rango de fechas."""

from collections import defaultdict
from decimal import Decimal
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from . import pymes_services as svc
from .models import PymeCost, PymeCostCategory, PymePayment, PymeSale, PymeSupplierPayment

ZERO = Decimal("0")
MONEY = '"$" #,##0.00'
QTY = "#,##0.###"
DATE = "dd/mm/yyyy"
HEADER_FILL = PatternFill("solid", fgColor="3E2417")
HEADER_FONT = Font(bold=True, color="FFFFFF")
TOTAL_FONT = Font(bold=True)
THIN = Side(style="thin", color="D9CBB5")


def _num(value):
    return float(value or 0)


def _sheet(wb, title, headers, rows, money_cols=(), qty_cols=(), date_cols=(), widths=None, total_cols=()):
    ws = wb.create_sheet(title)
    ws.append(headers)
    for cell in ws[1]:
        cell.fill, cell.font = HEADER_FILL, HEADER_FONT
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    for row in rows:
        ws.append(row)
    last = ws.max_row
    for col in range(1, len(headers) + 1):
        letter = get_column_letter(col)
        fmt = MONEY if col in money_cols else QTY if col in qty_cols else DATE if col in date_cols else None
        if fmt:
            for r in range(2, last + 1):
                ws[f"{letter}{r}"].number_format = fmt
        ws.column_dimensions[letter].width = (widths or {}).get(col, 16)
    if rows and total_cols:
        total_row = last + 1
        ws.cell(row=total_row, column=1, value="TOTAL").font = TOTAL_FONT
        for col in total_cols:
            letter = get_column_letter(col)
            cell = ws.cell(row=total_row, column=col, value=f"=SUM({letter}2:{letter}{last})")
            cell.font, cell.number_format = TOTAL_FONT, MONEY
            cell.border = Border(top=THIN)
    ws.freeze_panes = "A2"
    if rows:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{last}"
    return ws


def build_workbook(business, start, end):
    """Arma el libro y devuelve los bytes del .xlsx."""
    sales = list(
        PymeSale.objects.filter(business=business, date__gte=start, date__lte=end)
        .select_related("client", "product", "order").prefetch_related("order__payment_parts").order_by("date", "id")
    )
    costs = list(
        PymeCost.objects.filter(business=business, date__gte=start, date__lte=end)
        .select_related("category", "product").prefetch_related("stock_movements__supply").order_by("date", "id")
    )
    payments = list(PymePayment.objects.filter(business=business, date__gte=start, date__lte=end).select_related("client").order_by("date", "id"))
    supplier_payments = list(PymeSupplierPayment.objects.filter(business=business, date__gte=start, date__lte=end).order_by("date", "id"))

    wb = Workbook()
    wb.remove(wb.active)

    # ---- Resumen ----
    by_month = defaultdict(lambda: {"sales": ZERO, "cash": ZERO, "costs": ZERO, "fixed": ZERO, "unpaid_costs": ZERO})
    for sale in sales:
        bucket = by_month[(sale.date.year, sale.date.month)]
        bucket["sales"] += sale.total
        if sale.paid:
            bucket["cash"] += sale.total
    for cost in costs:
        bucket = by_month[(cost.date.year, cost.date.month)]
        bucket["costs"] += cost.amount
        if cost.category.cost_type == PymeCostCategory.FIXED:
            bucket["fixed"] += cost.amount
        if not cost.paid:
            bucket["unpaid_costs"] += cost.amount
    ws = wb.create_sheet("Resumen")
    ws["A1"] = f"{business.name} - Reporte para la contadora"
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"] = f"Período: {start:%d/%m/%Y} al {end:%d/%m/%Y}"
    ws["A3"] = "Comprobantes no fiscales: ventas, compras y gastos cargados en el ERP."
    ws["A3"].font = Font(italic=True, color="7A6A5C")
    header_row = 5
    headers = ["Mes", "Ventas", "Cobrado al contado", "Ventas a cuenta", "Compras y gastos", "Gastos fijos", "Compras sin pagar", "Resultado"]
    for col, text in enumerate(headers, start=1):
        cell = ws.cell(row=header_row, column=col, value=text)
        cell.fill, cell.font = HEADER_FILL, HEADER_FONT
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    row = header_row
    for year, month in sorted(by_month):
        b = by_month[(year, month)]
        row += 1
        values = [f"{svc.MONTH_NAMES[month]} {year}", _num(b["sales"]), _num(b["cash"]), _num(b["sales"] - b["cash"]),
                  _num(b["costs"]), _num(b["fixed"]), _num(b["unpaid_costs"]), _num(b["sales"] - b["costs"])]
        for col, value in enumerate(values, start=1):
            cell = ws.cell(row=row, column=col, value=value)
            if col > 1:
                cell.number_format = MONEY
    if row > header_row:
        row += 1
        ws.cell(row=row, column=1, value="TOTAL").font = TOTAL_FONT
        for col in range(2, len(headers) + 1):
            letter = get_column_letter(col)
            cell = ws.cell(row=row, column=col, value=f"=SUM({letter}{header_row + 1}:{letter}{row - 1})")
            cell.font, cell.number_format, cell.border = TOTAL_FONT, MONEY, Border(top=THIN)
    else:
        ws.cell(row=header_row + 1, column=1, value="Sin movimientos en el período.")
    ws.column_dimensions["A"].width = 22
    for col in range(2, len(headers) + 1):
        ws.column_dimensions[get_column_letter(col)].width = 18

    # ---- Ventas ----
    sale_rows = []
    for sale in sales:
        unit = ("kg" if sale.product and sale.product.sale_unit == "kg" else business.unit_short) if sale.product_id else ""
        method = svc.order_method_label(sale.order) if sale.order_id else ""
        sale_rows.append([
            sale.date, sale.order.number if sale.order_id else None, sale.client.name, sale.product_name or "Venta",
            _num(sale.quantity), unit, _num(sale.unit_price), _num(sale.total),
            "Cobrado" if sale.paid else "A cuenta", method if sale.paid else "", sale.notes,
        ])
    _sheet(wb, "Ventas", ["Fecha", "N° pedido", "Cliente", "Producto", "Cantidad", "Unidad", "Precio unitario", "Total", "Estado", "Medio de pago", "Nota"],
           sale_rows, money_cols=(7, 8), qty_cols=(5,), date_cols=(1,), widths={3: 24, 4: 30, 11: 30}, total_cols=(8,))

    # ---- Compras y gastos ----
    cost_rows = []
    for cost in costs:
        qty, unit = None, ""
        if cost.product_id:
            qty, unit = _num(cost.product_quantity), ("kg" if cost.product.sale_unit == "kg" else business.unit_short)
        else:
            movement = next(iter(cost.stock_movements.all()), None)
            if movement is not None:
                qty, unit = _num(movement.quantity), movement.supply.unit
        cost_rows.append([
            cost.date, cost.category.name, "Fijo" if cost.category.cost_type == PymeCostCategory.FIXED else "Variable",
            cost.item, cost.supplier or "", qty, unit, _num(cost.amount), "Sí" if cost.paid else "No",
            svc.PAY_LABELS.get(cost.payment_method, cost.payment_method) if cost.paid else "", cost.notes,
        ])
    _sheet(wb, "Compras y gastos", ["Fecha", "Rubro", "Tipo", "Ítem", "Proveedor", "Cantidad", "Unidad", "Importe", "Pagado", "Medio de pago", "Nota"],
           cost_rows, money_cols=(8,), qty_cols=(6,), date_cols=(1,), widths={2: 22, 4: 28, 5: 24, 7: 9, 11: 30}, total_cols=(8,))

    # ---- Cobros (cuenta corriente) ----
    _sheet(wb, "Cobros", ["Fecha", "Cliente", "Importe", "Medio de pago", "Nota"],
           [[p.date, p.client.name, _num(p.amount), p.get_method_display(), p.notes] for p in payments],
           money_cols=(3,), date_cols=(1,), widths={2: 26, 5: 34}, total_cols=(3,))

    # ---- Pagos a proveedores ----
    _sheet(wb, "Pagos a proveedores", ["Fecha", "Proveedor", "Importe", "Tipo", "Nota"],
           [[p.date, p.supplier, _num(p.amount), svc.PAY_LABELS.get(p.method, p.method), p.notes] for p in supplier_payments],
           money_cols=(3,), date_cols=(1,), widths={2: 26, 5: 40}, total_cols=(3,))

    buffer = BytesIO()
    wb.save(buffer)
    return buffer.getvalue()
