"""Asistente conversado de la billetera (OpenAI, function calling).

- Las herramientas de consulta (saldos, metas, como viene el negocio...) se ejecutan y su resultado vuelve al modelo.
- Las herramientas de carga NO guardan nada: devuelven una "propuesta" que la pantalla muestra como tarjeta
  editable. Solo se guarda cuando el usuario toca Guardar, y pasa por las mismas validaciones que el formulario.
"""

import json
import logging
import os
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db.models import Sum
from django.utils import timezone

from . import pymes_services as svc
from . import wallet_services as wsvc

logger = logging.getLogger(__name__)

MODEL = os.environ.get("PYME_ASSISTANT_MODEL", "gpt-4o-mini")
MAX_HISTORY = 12
MAX_TOOL_ROUNDS = 4
MAX_MESSAGE_LENGTH = 600
DAYS = ["lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo"]


class AssistantUnavailable(Exception):
    pass


# ============================================================
# Definicion de herramientas
# ============================================================

def _fn(name, description, properties, required=()):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False},
        },
    }


DATE = {"type": "string", "description": "Fecha ISO AAAA-MM-DD. Si no la dice, hoy."}
AMOUNT = {"type": "number", "description": "Importe como numero. '12 lucas' = 12000, '1 palo' = 1000000, 'medio palo' = 500000."}

TOOLS = [
    # --- Consultas ---
    _fn("ver_saldos", "Saldo actual de cada cuenta personal (efectivo, banco, dolares, tarjetas) y total.", {}),
    _fn("ver_mes_personal", "Ingresos, gastos por categoria, ahorro y presupuestos de un mes de la billetera personal.",
        {"mes": {"type": "string", "description": "AAAA-MM. Si no lo dice, el mes actual."}}),
    _fn("ver_metas", "Estado de las metas de ahorro: cuanto lleva, cuanto falta, cuanto apartar por mes.", {}),
    _fn("ver_proximos", "Gastos fijos pendientes del mes, cuotas de los proximos meses y vencimientos de tarjeta.", {}),
    _fn("ver_retiro_sugerido", "Cuanto puede retirar del negocio sin dejarlo corto y como se calcula.", {}),
    _fn("ver_negocio", "Ventas, costos, resultado, unidades y mejores clientes/productos del negocio en un periodo.",
        {"periodo": {"type": "string", "enum": ["mes", "mes_pasado", "6m", "12m", "anio"], "description": "Por defecto 'mes'."}}),
    _fn("ver_deudores", "Clientes del negocio que deben plata (cuenta corriente) y desde hace cuanto.", {}),
    # --- Propuestas de carga (requieren confirmacion) ---
    _fn("proponer_gasto", "Propone cargar un gasto personal.", {
        "importe": AMOUNT, "categoria": {"type": "string"}, "cuenta": {"type": "string", "description": "Nombre de la cuenta. Si dice 'con la tarjeta', la tarjeta."},
        "descripcion": {"type": "string"}, "fecha": DATE,
    }, ["importe"]),
    _fn("proponer_ingreso", "Propone cargar un ingreso personal que NO sea retiro del negocio (sueldo, alquiler cobrado, etc.).", {
        "importe": AMOUNT, "categoria": {"type": "string"}, "cuenta": {"type": "string"}, "descripcion": {"type": "string"}, "fecha": DATE,
    }, ["importe"]),
    _fn("proponer_retiro", "Propone registrar plata que saca del negocio para uso personal.", {
        "importe": AMOUNT, "cuenta": {"type": "string", "description": "Cuenta personal donde entra la plata."}, "fecha": DATE,
    }, ["importe"]),
    _fn("proponer_transferencia", "Propone mover plata entre cuentas propias: pagar la tarjeta, comprar dolares, sacar del cajero.", {
        "desde": {"type": "string"}, "hacia": {"type": "string"}, "importe_sale": AMOUNT,
        "importe_entra": {"type": "number", "description": "Solo si cambia de moneda: cuantos dolares (o pesos) entran."}, "fecha": DATE,
    }, ["desde", "hacia", "importe_sale"]),
    _fn("proponer_cuotas", "Propone una compra en cuotas con tarjeta.", {
        "descripcion": {"type": "string"}, "importe_total": AMOUNT, "cuotas": {"type": "integer"},
        "categoria": {"type": "string"}, "cuenta": {"type": "string"}, "primera_cuota": DATE,
    }, ["descripcion", "importe_total", "cuotas"]),
    _fn("proponer_meta", "Propone crear una meta de ahorro.", {
        "nombre": {"type": "string"}, "objetivo": AMOUNT, "moneda": {"type": "string", "enum": ["ARS", "USD"]},
        "fecha_limite": {"type": "string", "description": "AAAA-MM-DD, opcional."},
    }, ["nombre", "objetivo"]),
    _fn("proponer_aporte_meta", "Propone apartar plata para una meta existente (negativo = sacar de la meta).", {
        "meta": {"type": "string"}, "importe": {"type": "number"},
    }, ["meta", "importe"]),
    _fn("proponer_venta", "Propone cargar una VENTA del negocio (ERP).", {
        "cliente": {"type": "string"}, "producto": {"type": "string"}, "cantidad": {"type": "number"},
        "precio_unitario": {"type": "number", "description": "Opcional: si no lo dice, se usa el precio del cliente."},
        "cobrado": {"type": "boolean", "description": "False si dice que quedo debiendo / a cuenta."}, "fecha": DATE,
    }, ["cliente", "cantidad"]),
    _fn("proponer_costo", "Propone cargar un COSTO del negocio (ERP): mercaderia, sueldos, servicios del local, etc.", {
        "rubro": {"type": "string"}, "item": {"type": "string"}, "importe": AMOUNT, "proveedor": {"type": "string"}, "fecha": DATE,
    }, ["importe"]),
]
SCREENS = {
    "carga": ("erp", "carga"), "metricas": ("erp", "metricas"), "clientes": ("erp", "clientes"),
    "cuenta_corriente": ("erp", "cuenta"), "insumos": ("erp", "insumos"),
    "billetera": ("wallet", "inicio"), "movimientos": ("wallet", "movimientos"), "metas": ("wallet", "metas"),
    "presupuesto": ("wallet", "presupuesto"), "evolucion": ("wallet", "evolucion"), "cuentas": ("wallet", "config"),
}

TOOLS += [
    _fn("ver_dia", "Ventas y costos del negocio cargados en un dia.", {"fecha": DATE}),
    _fn("ver_cliente", "Ficha de un cliente del negocio: precio actual, ultimo precio cobrado, compras de los ultimos 90 dias y deuda.",
        {"cliente": {"type": "string"}}, ["cliente"]),
    _fn("ver_stock", "Stock de insumos del negocio, minimos y cuales estan bajos.", {}),
    _fn("ver_sugerencias", "Sugerencias de mejora del sistema ya anotadas y su estado (nueva, planificada con fecha, hecha).", {}),
    _fn("registrar_sugerencia", "Anota una idea, queja o problema del usuario sobre el SISTEMA (no sobre su plata) para planificar mejoras. Se guarda directo.", {
        "mensaje": {"type": "string", "description": "La sugerencia en palabras claras y concretas."},
        "tipo": {"type": "string", "enum": ["idea", "problem", "question"]},
    }, ["mensaje"]),
    _fn("proponer_cobro", "Propone registrar un cobro de un cliente que debia (cuenta corriente del negocio).", {
        "cliente": {"type": "string"}, "importe": AMOUNT,
        "medio": {"type": "string", "enum": ["efectivo", "transferencia", "mercadopago", "cheque", "otro"]}, "fecha": DATE,
    }, ["cliente", "importe"]),
    _fn("proponer_stock", "Propone un movimiento de stock de un insumo: consumo, conteo fisico o entrada sin costo.", {
        "insumo": {"type": "string"}, "tipo": {"type": "string", "enum": ["consumo", "conteo", "entrada"]},
        "cantidad": {"type": "number"}, "fecha": DATE,
    }, ["insumo", "tipo", "cantidad"]),
    _fn("proponer_precio_cliente", "Propone cambiar el precio actual (por unidad de venta) de un cliente del negocio.", {
        "cliente": {"type": "string"}, "precio": AMOUNT,
    }, ["cliente", "precio"]),
    _fn("ir_a", "Ofrece un boton para ir a una pantalla del sistema cuando el usuario pregunta donde esta algo.", {
        "pantalla": {"type": "string", "enum": list(SCREENS)},
    }, ["pantalla"]),
]
PROPOSAL_TOOLS = {tool["function"]["name"] for tool in TOOLS if tool["function"]["name"].startswith("proponer_")} | {"ir_a"}


# ============================================================
# Contexto
# ============================================================


class AssistantContext:
    def __init__(self, business, today=None, user=None, page="", urls=None):
        self.business = business
        self.user = user
        self.page = str(page or "")[:60]
        self.urls = urls or {}
        self.today = today or timezone.localdate()
        self.settings = wsvc.ensure_setup(business)
        self.money = wsvc.WalletMoney.load("ARS", need_rates=business.wallet_accounts.filter(kind="usd").exists())
        self.accounts = list(business.wallet_accounts.filter(active=True))
        self.categories = list(business.wallet_categories.filter(active=True))
        self.goals = list(business.wallet_goals.filter(archived=False))
        self.products = list(business.products.filter(active=True))
        self.cost_categories = list(business.cost_categories.filter(active=True))
        self.supplies = list(business.supplies.filter(active=True))

    def system_prompt(self):
        clients = list(self.business.clients.filter(active=True).order_by("name").values_list("name", flat=True)[:80])
        expense = [c.name for c in self.categories if c.kind == "expense"]
        income = [c.name for c in self.categories if c.kind == "income"]
        accounts = [f"{a.name} ({a.get_kind_display()}{', USD' if a.currency == 'USD' else ''})" for a in self.accounts]
        return f"""Sos el asistente de todo el sistema de "{self.business.name}" ({self.business.tagline}): el ERP del negocio (ventas, costos, clientes, cuenta corriente, insumos, metricas) y la billetera personal del duenio. Hablas en castellano rioplatense, corto y claro.
Hoy es {DAYS[self.today.weekday()]} {self.today:%d/%m/%Y} ({self.today.isoformat()}). El usuario esta en la pantalla: {self.page or "desconocida"}.

Que podes hacer:
- Responder preguntas usando SOLO las herramientas ver_* (nunca inventes numeros; si no tenes el dato, decilo).
- Preparar cargas con las herramientas proponer_*. Esas NO guardan: el usuario ve una tarjeta y confirma. Despues de proponer, deci en una linea que revise la tarjeta y toque Guardar.
- Si en un mensaje hay varias cargas, proponelas todas.
- Si falta algo imprescindible (por ejemplo el importe), pregunta antes de proponer.
- Montos: "lucas" = miles, "palo" = millon. Si dice "ayer", calcula la fecha.
- Retiro del negocio ("saque 300 lucas de Naif", "me pague") -> proponer_retiro. Gasto personal -> proponer_gasto. Algo del negocio (mercaderia, sueldos del local, ventas a clientes) -> proponer_costo / proponer_venta.
- Las ventas se cargan en {self.business.unit_plural} ("{self.business.unit_short}"); "media docena" = 0.5.
- No des consejos de inversion especificos (acciones, cripto puntuales); si podes sugerir ordenar gastos o apartar para metas.
- Si pregunta donde esta algo o como se hace algo en el sistema, explicalo en 1-2 lineas y ofrece ir_a.
- Mejoras del sistema: si el usuario se queja, dice que algo le cuesta, le falta algo o propone una idea sobre el SISTEMA, anotalo con registrar_sugerencia (en palabras claras y concretas) y contale que quedo anotado para una proxima actualizacion. Si te pide feedback o te responde una pregunta sobre como mejorar el sistema, hace como mucho UNA repregunta corta para entender mejor (que pantalla, que intentaba hacer) y anotalo. Si pregunta por mejoras pedidas, usa ver_sugerencias.

Cuentas personales: {", ".join(accounts) or "ninguna"}
Categorias de gasto: {", ".join(expense)}
Categorias de ingreso: {", ".join(income)}
Metas: {", ".join(f"{g.name} ({g.currency})" for g in self.goals) or "ninguna"}
Productos del negocio: {", ".join(p.name for p in self.products)}
Rubros de costo del negocio: {", ".join(c.name for c in self.cost_categories)}
Insumos con stock: {", ".join(f"{x.name} ({x.unit})" for x in self.supplies) or "ninguno"}
Clientes del negocio: {", ".join(clients)}"""

    # --- busquedas por nombre ---

    @staticmethod
    def _match(items, name, attr="name"):
        if not name:
            return None
        key = svc.normalize_name(name).lower()
        exact = [item for item in items if getattr(item, attr).lower() == key]
        if exact:
            return exact[0]
        partial = [item for item in items if key in getattr(item, attr).lower() or getattr(item, attr).lower() in key]
        return partial[0] if len(partial) == 1 else None

    def account(self, name, prefer_kind=None):
        found = self._match(self.accounts, name)
        if not found and name and "tarjeta" in name.lower():
            prefer_kind = "card"
        if not found and prefer_kind:
            found = next((a for a in self.accounts if a.kind == prefer_kind), None)
        return found or next((a for a in self.accounts if a.kind == "cash"), self.accounts[0] if self.accounts else None)

    def category(self, name, kind):
        options = [c for c in self.categories if c.kind == kind]
        return self._match(options, name) or self._match(options, "Otros" if kind == "expense" else "Otros ingresos")

    def date(self, value):
        try:
            return svc.parse_day(value, today=self.today).isoformat()
        except svc.FieldError:
            return self.today.isoformat()

    # ============================================================
    # Consultas
    # ============================================================

    def run_query(self, name, args):
        today, money = self.today, self.money
        if name == "ver_saldos":
            rows, totals = wsvc.account_balances(self.business, today, money)
            return {
                "cuentas": [{"cuenta": r["account"].name, "tipo": r["account"].get_kind_display(), "saldo": float(r["balance"]),
                             "moneda": r["account"].currency, "cuotas_futuras": float(-r["future"]) if r["is_card"] else None} for r in rows],
                "disponible_pesos": float(totals["available_ars"]), "dolares": float(totals["usd"]),
                "deuda_tarjetas": float(totals["card_debt_ars"]), "patrimonio_en_pesos": float(totals["net_worth_ars"]),
            }
        if name == "ver_mes_personal":
            try:
                year, month = (int(x) for x in str(args.get("mes") or "").split("-"))
                start = svc.month_start(today.replace(year=year, month=month, day=1))
            except (ValueError, TypeError):
                start = svc.month_start(today)
            end = svc.add_months(start, 1) - timedelta(days=1)
            rows = wsvc.movement_rows(self.business, start, end, money)
            totals, bars = wsvc.period_totals(rows, money, wsvc.business_profit_by_day(self.business, start, end))
            spent = {}
            for row in rows:
                if row["movement"].kind == "expense" and row["movement"].category_id:
                    spent[row["movement"].category_id] = spent.get(row["movement"].category_id, Decimal("0")) + row["ars"]
            budgets = wsvc.budget_rows(self.business, start.year, start.month, spent, money, end)
            return {
                "mes": f"{start:%Y-%m}", "ingresos": float(totals["income"]), "gastos": float(totals["expense"]),
                "ganancia_neta_negocio": float(totals["business_profit"]), "ingresos_personales": float(totals["personal_income"]),
                "retiros_del_negocio": float(totals["withdrawals"]), "ahorro": float(totals["saved"]),
                "tasa_ahorro_pct": float(totals["savings_rate"]) if totals["savings_rate"] is not None else None,
                "gastos_por_categoria": [{"categoria": b["name"], "total": float(b["total"])} for b in bars],
                "presupuestos": [{"categoria": b["category"].name, "presupuesto": float(b["amount_raw"]), "usado_pct": b["percent"]} for b in budgets if b["amount_raw"]],
            }
        if name == "ver_metas":
            return [{"meta": g["goal"].name, "objetivo": float(g["goal"].target_amount), "moneda": g["goal"].currency,
                     "ahorrado": float(g["saved"]), "falta": float(g["remaining"]), "avance_pct": g["progress"],
                     "fecha_limite": g["goal"].deadline.isoformat() if g["goal"].deadline else None,
                     "apartar_por_mes": float(g["monthly_needed"]) if g["monthly_needed"] else None, "atrasada": g["behind"]}
                    for g in wsvc.goals_status(self.business, today)]
        if name == "ver_proximos":
            balances, _ = wsvc.account_balances(self.business, today, money)
            return {
                "gastos_fijos_pendientes": [{"descripcion": p["recurring"].description, "importe": float(p["recurring"].amount), "dia": p["due"].day, "vencido": p["overdue"]} for p in wsvc.pending_recurring(self.business, today)],
                "cuotas_por_mes": [{"mes": r["label"], "total": float(r["total"])} for r in wsvc.upcoming_installments(self.business, today)],
                "vencimientos_tarjeta": [{"tarjeta": a["account"].name, "vence": a["due"].isoformat(), "deuda": float(a["debt"])} for a in wsvc.card_due_alerts(balances, today, days_ahead=31)],
            }
        if name == "ver_retiro_sugerido":
            w = wsvc.withdrawal_suggestion(self.business, self.settings, today)
            return {"desde": w["since"].isoformat(), "ganancia_negocio": float(w["profit"]), "ya_retirado": float(w["withdrawn"]),
                    "sin_retirar": float(w["unwithdrawn"]), "colchon": float(w["cushion"]),
                    "costos_promedio_mensuales": float(w["avg_monthly_costs"]), "sugerido": float(w["suggested"])}
        if name == "ver_negocio":
            key = args.get("periodo") or "mes"
            if key in ("mes", "mes_pasado"):
                start = svc.month_start(today) if key == "mes" else svc.add_months(svc.month_start(today), -1)
                period = svc.Period(key="custom", years=[start.year], months=[start.month], label=key)
            else:
                from django.http import QueryDict
                period = svc.resolve_period(QueryDict("rango=" + {"anio": "ytd"}.get(key, key)), today=today, reference_day=today)
            sales, costs = svc.load_period_rows(self.business, period)
            totals = svc.summarize(sales, costs, svc.Money())
            charts = svc.build_charts(period, sales, costs, svc.Money())
            clients = {}
            for row in sales:
                clients[row["client__name"]] = clients.get(row["client__name"], 0) + float(row["total"])
            return {
                "periodo": key, "ventas": float(totals["sales"]), "costos": float(totals["costs"]), "resultado": float(totals["result"]),
                "margen_pct": float(totals["margin_percent"]), f"{self.business.unit_plural}_vendidas": float(totals["units"]),
                "precio_promedio": float(totals["avg_price_per_unit"]), "costos_fijos": float(totals["fixed_costs"]),
                "costos_variables": float(totals["variable_costs"]),
                "mejores_clientes": sorted(clients.items(), key=lambda i: -i[1])[:5],
                "producto_principal": charts["top_product"]["name"] if charts["top_product"] else None,
            }
        if name == "ver_deudores":
            rows, totals = svc.receivables(self.business, today)
            return {"total": float(totals["balance"]), "clientes": [
                {"cliente": r["name"], "saldo": float(r["balance"]), "dias_deuda_mas_vieja": r["oldest_days"]} for r in rows[:15]]}
        if name == "ver_dia":
            day = svc.safe_day(args.get("fecha"), default=today)
            sales = list(self.business.sales.filter(date=day).select_related("client", "product")[:60])
            costs = list(self.business.costs.filter(date=day).select_related("category")[:60])
            return {
                "fecha": day.isoformat(),
                "ventas": [{"cliente": x.client.name, "producto": x.product_name, "cantidad": float(x.quantity),
                            "total": float(x.total), "cobrado": x.paid} for x in sales],
                "total_ventas": float(sum((x.total for x in sales), Decimal("0"))),
                "costos": [{"rubro": x.category.name, "item": x.item, "importe": float(x.amount)} for x in costs],
                "total_costos": float(sum((x.amount for x in costs), Decimal("0"))),
            }
        if name == "ver_cliente":
            client = self._client(args.get("cliente"))
            if not client:
                return {"error": "no encontre ese cliente", "parecidos": self._similar_clients(args.get("cliente"))}
            since = today - timedelta(days=90)
            recent = client.sales.filter(date__gte=since)
            last = client.sales.filter(unit_price__gt=0).order_by("-date", "-created_at").first()
            debt = next((r for r in svc.receivables(self.business, today)[0] if r["client_id"] == client.id), None)
            return {
                "cliente": client.name, "activo": client.active, "precio_actual": float(client.current_price),
                "ultimo_precio_cobrado": float(last.unit_price) if last else None,
                "ultima_compra": last.date.isoformat() if last else None,
                "compras_90_dias": recent.count(),
                f"{self.business.unit_plural}_90_dias": float(recent.aggregate(s=Sum("quantity"))["s"] or 0),
                "total_90_dias": float(recent.aggregate(s=Sum("total"))["s"] or 0),
                "deuda": float(debt["balance"]) if debt else 0.0,
            }
        if name == "ver_stock":
            return [{"insumo": r["supply"].name, "stock": float(r["stock"]), "unidad": r["supply"].unit,
                     "minimo": float(r["supply"].min_stock), "bajo": r["low"] or r["empty"]} for r in svc.supply_levels(self.business)]
        if name == "ver_sugerencias":
            return [{"sugerencia": f.message, "estado": f.get_status_display(),
                     "planificada_para": f.planned_for.isoformat() if f.planned_for else None, "respuesta": f.response or None}
                    for f in self.business.feedback.exclude(status="discarded")[:20]]
        if name == "registrar_sugerencia":
            from .models import PymeFeedback

            message = str(args.get("mensaje") or "").strip()[:2000]
            if not message:
                return {"error": "sugerencia vacia"}
            PymeFeedback.objects.create(
                business=self.business, user=self.user if self.user and self.user.is_authenticated else None,
                kind=args.get("tipo") if args.get("tipo") in ("idea", "problem", "question") else "idea",
                page=self.page, message=message,
            )
            self.feedback_saved = True
            return {"estado": "anotada para una proxima actualizacion"}
        return {"error": "herramienta desconocida"}

    def _client(self, name):
        name = svc.normalize_name(name)
        if not name:
            return None
        exact = self.business.clients.filter(name__iexact=name).first()
        if exact:
            return exact
        partial = list(self.business.clients.filter(name__icontains=name)[:2])
        return partial[0] if len(partial) == 1 else None

    def _similar_clients(self, name):
        first = svc.normalize_name(name)[:3]
        return list(self.business.clients.filter(name__icontains=first).values_list("name", flat=True)[:8]) if first else []

    # ============================================================
    # Propuestas -> campos del formulario real
    # ============================================================

    def build_proposal(self, name, args):
        amount = args.get("importe")
        if name in ("proponer_gasto", "proponer_ingreso"):
            kind = "expense" if name == "proponer_gasto" else "income"
            category = self.category(args.get("categoria"), kind)
            account = self.account(args.get("cuenta"))
            return {"type": kind, "target": "wallet", "values": {
                "action": kind, "amount": amount, "category_id": category.id if category else "",
                "account_id": account.id if account else "", "description": args.get("descripcion") or "", "date": self.date(args.get("fecha")),
            }}
        if name == "proponer_retiro":
            account = self.account(args.get("cuenta"))
            return {"type": "withdrawal", "target": "wallet", "values": {
                "action": "withdrawal", "amount": amount, "account_id": account.id if account else "", "date": self.date(args.get("fecha")),
            }}
        if name == "proponer_transferencia":
            source = self.account(args.get("desde"))
            target = self.account(args.get("hacia"))
            return {"type": "transfer", "target": "wallet", "values": {
                "action": "transfer", "from_account_id": source.id if source else "", "to_account_id": target.id if target else "",
                "amount_from": args.get("importe_sale"), "amount_to": args.get("importe_entra") or "", "date": self.date(args.get("fecha")),
            }}
        if name == "proponer_cuotas":
            category = self.category(args.get("categoria"), "expense")
            account = self.account(args.get("cuenta"), prefer_kind="card")
            return {"type": "installments", "target": "wallet", "values": {
                "action": "installments", "description": args.get("descripcion") or "", "total_amount": args.get("importe_total"),
                "installments": args.get("cuotas"), "category_id": category.id if category else "",
                "account_id": account.id if account else "", "first_date": self.date(args.get("primera_cuota")),
            }}
        if name == "proponer_meta":
            return {"type": "goal", "target": "wallet", "values": {
                "action": "goal", "name": args.get("nombre") or "", "target_amount": args.get("objetivo"),
                "currency": args.get("moneda") if args.get("moneda") in ("ARS", "USD") else "ARS", "deadline": args.get("fecha_limite") or "",
            }}
        if name == "proponer_aporte_meta":
            goal = self._match(self.goals, args.get("meta"))
            return {"type": "goal_contribution", "target": "wallet", "values": {
                "action": "goal_contribution", "goal_id": goal.id if goal else "", "amount": args.get("importe"),
            }}
        if name == "proponer_venta":
            product = self._match(self.products, args.get("producto")) or (self.products[0] if self.products else None)
            client = self.business.clients.filter(name__iexact=svc.normalize_name(args.get("cliente"))).first()
            return {"type": "sale", "target": "erp", "values": {
                "action": "sale", "client": client.name if client else (args.get("cliente") or ""),
                "product_id": product.id if product else "", "quantity": args.get("cantidad"),
                "unit_price": args.get("precio_unitario") or "", "paid": args.get("cobrado", True) is not False, "date": self.date(args.get("fecha")),
            }, "new_client": client is None}
        if name == "proponer_costo":
            category = self._match(self.cost_categories, args.get("rubro")) or self._match(self.cost_categories, "OTRO")
            return {"type": "cost", "target": "erp", "values": {
                "action": "cost", "category_id": category.id if category else "", "item": args.get("item") or "Costo general",
                "amount": amount, "supplier": args.get("proveedor") or "", "paid": True, "date": self.date(args.get("fecha")),
            }}
        if name == "proponer_cobro":
            client = self._client(args.get("cliente"))
            return {"type": "payment", "target": "erp", "values": {
                "action": "payment", "client": client.name if client else (args.get("cliente") or ""), "amount": amount,
                "method": args.get("medio") or "efectivo", "date": self.date(args.get("fecha")),
            }, "new_client": client is None}
        if name == "proponer_stock":
            supply = self._match(self.supplies, args.get("insumo"))
            kind = {"consumo": "out", "conteo": "count", "entrada": "in"}.get(args.get("tipo"), "out")
            return {"type": "stock", "target": "erp", "values": {
                "action": "stock", "supply_id": supply.id if supply else "", "kind": kind,
                "quantity": args.get("cantidad"), "date": self.date(args.get("fecha")),
            }}
        if name == "proponer_precio_cliente":
            client = self._client(args.get("cliente"))
            if not client:
                return None
            return {"type": "client_price", "target": "erp", "values": {
                "action": "client_update", "client_id": client.id, "client_name": client.name,
                "current_price": args.get("precio"), "active": True,
            }}
        if name == "ir_a":
            target, tab = SCREENS.get(args.get("pantalla"), ("erp", "carga"))
            base = self.urls.get("wallet" if target == "wallet" else "erp", "")
            return {"type": "link", "target": target,
                    "values": {"url": f"{base}?tab={tab}", "label": str(args.get("pantalla", "")).replace("_", " ")}}
        return None


# ============================================================
# Datos para la pantalla (listas para armar las tarjetas)
# ============================================================


def page_data(business, urls):
    """Lo que necesita el JS del asistente para dibujar tarjetas editables. Solo lee, no escribe."""
    from .models import PymePayment

    return {
        "urls": urls,
        "unit": business.unit_plural,
        "accounts": [{"id": a.id, "name": a.name, "currency": a.currency, "kind": a.kind} for a in business.wallet_accounts.filter(active=True)],
        "expense_categories": [{"id": c.id, "name": c.name} for c in business.wallet_categories.filter(active=True, kind="expense")],
        "income_categories": [{"id": c.id, "name": c.name} for c in business.wallet_categories.filter(active=True, kind="income")],
        "goals": [{"id": g.id, "name": g.name} for g in business.wallet_goals.filter(archived=False)],
        "products": [{"id": p.id, "name": p.name} for p in business.products.filter(active=True)],
        "cost_categories": [{"id": c.id, "name": c.name} for c in business.cost_categories.filter(active=True)],
        "supplies": [{"id": x.id, "name": f"{x.name} ({x.unit})"} for x in business.supplies.filter(active=True)],
        "clients": list(business.clients.filter(active=True).order_by("name").values_list("name", flat=True)),
        "payment_methods": [{"id": k, "name": v} for k, v in PymePayment.METHOD_CHOICES],
    }


# ============================================================
# Conversacion
# ============================================================


def is_configured():
    return bool(os.environ.get("OPENAI_API_KEY") or getattr(settings, "OPENAI_API_KEY", None))


def _client():
    api_key = os.environ.get("OPENAI_API_KEY") or getattr(settings, "OPENAI_API_KEY", None)
    if not api_key:
        raise AssistantUnavailable("El asistente no está configurado (falta OPENAI_API_KEY).")
    from openai import OpenAI

    return OpenAI(api_key=api_key, timeout=40)


def _clean_history(history):
    messages = []
    for item in (history or [])[-MAX_HISTORY:]:
        role = item.get("role") if isinstance(item, dict) else None
        content = str(item.get("content") or "")[:2000] if isinstance(item, dict) else ""
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content})
    return messages


def _json_default(value):
    if isinstance(value, Decimal):
        return float(value)
    return str(value)


def chat(business, message, history=None, client=None, today=None, user=None, page="", urls=None):
    """Devuelve {"reply": str, "proposals": [...], "feedback_saved": bool}"""
    message = str(message or "").strip()[:MAX_MESSAGE_LENGTH]
    if not message:
        return {"reply": "Escribime que queres cargar o consultar.", "proposals": []}
    ctx = AssistantContext(business, today=today, user=user, page=page, urls=urls)
    ctx.feedback_saved = False
    client = client or _client()
    messages = [{"role": "system", "content": ctx.system_prompt()}, *_clean_history(history), {"role": "user", "content": message}]
    proposals = []
    for _ in range(MAX_TOOL_ROUNDS):
        try:
            response = client.chat.completions.create(model=MODEL, messages=messages, tools=TOOLS, tool_choice="auto", temperature=0.2)
        except Exception as error:
            if getattr(error, "code", None) in ("insufficient_quota", "credit_balance_exhausted") or "insufficient_quota" in str(error):
                raise AssistantUnavailable("La cuenta de OpenAI se quedo sin credito. Carga saldo en platform.openai.com y volve a probar.")
            raise
        choice = response.choices[0].message
        calls = choice.tool_calls or []
        if not calls:
            return {"reply": (choice.content or "").strip() or "Listo.", "proposals": proposals, "feedback_saved": ctx.feedback_saved}
        messages.append({
            "role": "assistant", "content": choice.content or "",
            "tool_calls": [{"id": c.id, "type": "function", "function": {"name": c.function.name, "arguments": c.function.arguments}} for c in calls],
        })
        for call in calls:
            try:
                args = json.loads(call.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            name = call.function.name
            try:
                if name in PROPOSAL_TOOLS:
                    proposal = ctx.build_proposal(name, args)
                    if proposal:
                        proposal["id"] = call.id
                        proposals.append(proposal)
                    result = {"estado": "propuesta mostrada al usuario; falta que confirme con Guardar"}
                else:
                    result = ctx.run_query(name, args)
            except Exception:  # una herramienta rota no debe tirar abajo la conversacion
                logger.exception("Fallo la herramienta %s del asistente", name)
                result = {"error": "no se pudo obtener ese dato"}
            messages.append({"role": "tool", "tool_call_id": call.id, "content": json.dumps(result, default=_json_default, ensure_ascii=False)})
    return {"reply": "Te preparé lo que pude; revisá las tarjetas." if proposals else "No llegué a una respuesta, probá de nuevo.", "proposals": proposals, "feedback_saved": ctx.feedback_saved}
