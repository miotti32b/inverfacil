"""ERP PyMEs, paso 2/3: datos.

- Crea los negocios "naif" y "rodriguez" y asigna los usuarios existentes (dino / joel) como miembros.
- Todo lo que ya existia en las tablas Naif pasa a pertenecer a "naif".
- Copia los datos de las tablas Rodriguez* al negocio "rodriguez" (las tablas viejas se borran en 0053).
- Unifica clientes escritos con distinta mayuscula/espacios ("maxi" / "Maxi" -> un solo cliente).
- Convierte cliente, producto y rubro de costo de texto a relaciones (FK).
- Asigna rubro a costos sin rubro usando el item (HARINA -> MASA, etc.); el resto va a "SIN RUBRO".

No borra ventas ni costos. Es idempotente: se puede volver a correr sin duplicar.
"""

from collections import Counter, defaultdict

from django.db import migrations
from django.db.models import Count


NAIF_PRODUCTS = [
    ("1", "Arabes"),
    ("2", "Saladas"),
    ("3", "Dulces"),
    ("4", "Pollo"),
    ("5", "Jamon y queso"),
    ("6", "Salame y muzza"),
    ("7", "Fugazza"),
    ("8", "Abiertas"),
    ("9", "caprese"),
    ("10", "picantes"),
    ("11", "envio"),
]

NAIF_COST_CATEGORY_ITEMS = {
    "CARNE": ["MOLIDA COM", "MOLIDA ESP", "POLLO"],
    "VERDURA": ["AJO", "CEBOLLA", "TOMATE", "LIMON", "VERDEO", "PEREJIL", "PIM ROJO"],
    "MASA": ["HARINA", "LEVADURA", "AZUCAR", "HUEVOS", "ACEITE", "SAL"],
    "DESCARTABLE": [
        "CAJA GRAN", "CAJA CHIC", "PAPEL SERV", "FOLEX GRAN", "FOLEX CHIC", "BOLSA CEBOL",
        "BOLSA MASA", "BOLSA BASURA", "BOLSA CAMISETA", "HILO", "GUANTES", "CAJA PIZA",
    ],
    "ESPECIAS": ["ACEITE", "SAL", "PIMIENTA"],
    "EMBUTIDO": ["JAMONADA", "SALAME", "MUZZA"],
    "LIMPIEZA": ["CLORO", "DETERGENTE", "DESINFECTANTE"],
    "EMPLEADOS": ["MELINA"],
    "SOCIA MARI": ["SOCIA MARI"],
    "OTRO": ["Costo general"],
}
NAIF_FIXED_CATEGORIES = {"EMPLEADOS", "SOCIA MARI", "OTRO", "LIMPIEZA"}

RODRIGUEZ_PRODUCTS = [
    ("pollo-entero", "Pollo entero"),
    ("pechuga", "Pechuga"),
    ("pata-muslo", "Pata muslo"),
    ("alitas", "Alitas"),
    ("milanesas-pollo", "Milanesas de pollo"),
    ("hamburguesas-pollo", "Hamburguesas de pollo"),
    ("huevos-maple", "Maple de huevos"),
    ("huevos-docena", "Docena de huevos"),
    ("suprema", "Suprema"),
    ("menudos", "Menudos"),
    ("envio", "Envio"),
]

RODRIGUEZ_COST_CATEGORY_ITEMS = {
    "MERCADERIA": ["POLLO ENTERO", "PECHUGA", "PATA MUSLO", "ALITAS", "SUPREMA", "HUEVOS"],
    "ELABORADOS": ["MILANESAS", "HAMBURGUESAS"],
    "EMPAQUE": ["MAPLES", "BOLSAS", "BANDEJAS", "FILM", "ETIQUETAS", "CAJAS"],
    "FRIO": ["HIELO", "MANTENIMIENTO"],
    "LOGISTICA": ["COMBUSTIBLE", "REPARTO", "FLETE"],
    "SERVICIOS": ["LUZ", "GAS", "INTERNET", "TELEFONO"],
    "LIMPIEZA": ["LIMPIEZA", "DETERGENTE", "DESINFECTANTE"],
    "SUELDOS": ["REPARTIDOR", "OPERARIO", "ADMINISTRACION"],
    "OTRO": ["Costo general"],
}
RODRIGUEZ_FIXED_CATEGORIES = {"SERVICIOS", "SUELDOS", "OTRO"}

UNCATEGORIZED = "SIN RUBRO"
NON_UNIT_PRODUCT_NAMES = {"envio", "envío"}


def _norm(value):
    return " ".join(str(value or "").split())


def _key(value):
    return _norm(value).lower()


def _pick_display_name(variants):
    """De {"maxi": 471, "Maxi": 24} elige "Maxi": primero los que empiezan en mayuscula, luego el mas usado."""
    cleaned = Counter()
    for raw, count in variants.items():
        name = _norm(raw)
        if name:
            cleaned[name] += count
    if not cleaned:
        return "Particular"
    return sorted(cleaned.items(), key=lambda item: (not item[0][:1].isupper(), -item[1], item[0]))[0][0]


def _merge_clients(apps, business):
    Sale = apps.get_model("calculadora", "PymeSale")
    Client = apps.get_model("calculadora", "PymeClient")

    groups = defaultdict(lambda: {"variants": Counter(), "clients": []})
    for row in Sale.objects.filter(business=business).values("client").annotate(n=Count("id")):
        groups[_key(row["client"]) or "particular"]["variants"][row["client"]] += row["n"]
    for client in Client.objects.filter(business=business):
        groups[_key(client.name) or "particular"]["clients"].append(client)

    for group in groups.values():
        variants = Counter(group["variants"])
        for client in group["clients"]:
            variants[client.name] += 0
        display = _pick_display_name(variants)
        clients = sorted(group["clients"], key=lambda c: (c.current_price <= 0, c.id))
        if clients:
            keep, duplicates = clients[0], clients[1:]
            keep.name = display
            keep.active = any(c.active for c in clients)
            if keep.current_price <= 0:
                keep.current_price = max((c.current_price for c in clients), default=0)
            keep.save(update_fields=["name", "active", "current_price"])
            for duplicate in duplicates:
                duplicate.delete()
        else:
            keep = Client.objects.create(business=business, name=display)
        raw_names = list(group["variants"].keys())
        if raw_names:
            Sale.objects.filter(business=business, client__in=raw_names).update(client_ref=keep)


def _link_products(apps, business, seeds):
    Sale = apps.get_model("calculadora", "PymeSale")
    Product = apps.get_model("calculadora", "PymeProduct")

    by_code = {p.code.strip(): p for p in Product.objects.filter(business=business)}
    for code, name in seeds:
        if code not in by_code:
            by_code[code] = Product.objects.create(business=business, code=code, name=name)
    raw_rows = Sale.objects.filter(business=business).values("product_code", "product_name").distinct()
    raw_codes = defaultdict(set)
    for row in raw_rows:
        code = (row["product_code"] or "").strip()
        if not code:
            continue
        raw_codes[code].add(row["product_code"])
        if code not in by_code:
            by_code[code] = Product.objects.create(
                business=business, code=code[:24], name=_norm(row["product_name"]) or code, active=False,
            )
    for product in by_code.values():
        if product.name.strip().lower() in NON_UNIT_PRODUCT_NAMES and product.counts_as_unit:
            product.counts_as_unit = False
            product.save(update_fields=["counts_as_unit"])
    for code, raws in raw_codes.items():
        Sale.objects.filter(business=business, product_code__in=list(raws)).update(product_ref=by_code[code])


def _link_cost_categories(apps, business, category_items, fixed_names):
    Cost = apps.get_model("calculadora", "PymeCost")
    Category = apps.get_model("calculadora", "PymeCostCategory")
    Item = apps.get_model("calculadora", "PymeCostItem")

    categories = {c.name: c for c in Category.objects.filter(business=business)}

    def get_category(name):
        if name not in categories:
            categories[name] = Category.objects.create(business=business, name=name)
        return categories[name]

    for category_name, items in category_items.items():
        category = get_category(category_name)
        for item in items:
            Item.objects.get_or_create(category=category, name=item, defaults={"active": True})

    item_to_category = {}
    for category_name, items in category_items.items():
        for item in items:
            item_to_category.setdefault(item.upper(), category_name)

    for raw in Cost.objects.filter(business=business).values_list("category", flat=True).distinct():
        name = _norm(raw)
        if not name:
            continue
        Cost.objects.filter(business=business, category=raw).update(category_ref=get_category(name[:80]))

    blank_qs = Cost.objects.filter(business=business, category_ref__isnull=True)
    for raw_item in blank_qs.values_list("item", flat=True).distinct():
        target = item_to_category.get(_norm(raw_item).upper(), UNCATEGORIZED)
        blank_qs.filter(item=raw_item).update(category_ref=get_category(target))

    Category.objects.filter(business=business, name__in=fixed_names).update(cost_type="fixed")


def _copy_rodriguez(apps, business):
    """Copia las tablas Rodriguez* (sin uso actual) al modelo unificado. Idempotente por marca en notes."""
    RSale = apps.get_model("calculadora", "RodriguezSale")
    RCost = apps.get_model("calculadora", "RodriguezCost")
    RProduct = apps.get_model("calculadora", "RodriguezProduct")
    RClient = apps.get_model("calculadora", "RodriguezClient")
    RCategory = apps.get_model("calculadora", "RodriguezCostCategory")
    Sale = apps.get_model("calculadora", "PymeSale")
    Cost = apps.get_model("calculadora", "PymeCost")
    Product = apps.get_model("calculadora", "PymeProduct")
    Client = apps.get_model("calculadora", "PymeClient")
    Category = apps.get_model("calculadora", "PymeCostCategory")
    Item = apps.get_model("calculadora", "PymeCostItem")

    if Sale.objects.filter(business=business).exists() or Cost.objects.filter(business=business).exists():
        return  # ya copiado

    for product in RProduct.objects.all():
        Product.objects.get_or_create(
            business=business, code=product.code,
            defaults={"name": product.name, "suggested_price": product.suggested_price, "active": product.active},
        )
    seen_clients = set()
    for client in RClient.objects.all():
        if _key(client.name) in seen_clients:
            continue
        seen_clients.add(_key(client.name))
        Client.objects.create(business=business, name=_norm(client.name) or "Particular",
                              current_price=client.current_price, active=client.active)
    for category in RCategory.objects.all():
        new_category, _ = Category.objects.get_or_create(
            business=business, name=category.name,
            defaults={"active": category.active, "show_in_metrics": category.show_in_metrics},
        )
        for item in category.items.all():
            Item.objects.get_or_create(category=new_category, name=item.name, defaults={"active": item.active})

    Sale.objects.bulk_create([
        Sale(
            business=business, created_by_id=s.created_by_id, date=s.date, client=s.client,
            product_code=s.product_code, product_name=s.product_name, quantity=s.quantity,
            unit_price=s.unit_price, total=s.total, paid=s.paid, notes=s.notes,
        )
        for s in RSale.objects.all()
    ], batch_size=500)
    Cost.objects.bulk_create([
        Cost(
            business=business, created_by_id=c.created_by_id, date=c.date, category=c.category,
            item=c.item, amount=c.amount, supplier=c.supplier, paid=c.paid, notes=c.notes,
        )
        for c in RCost.objects.all()
    ], batch_size=500)


def forwards(apps, schema_editor):
    Business = apps.get_model("calculadora", "PymeBusiness")
    User = apps.get_model("auth", "User")
    Sale = apps.get_model("calculadora", "PymeSale")
    Cost = apps.get_model("calculadora", "PymeCost")
    Client = apps.get_model("calculadora", "PymeClient")
    Product = apps.get_model("calculadora", "PymeProduct")
    Category = apps.get_model("calculadora", "PymeCostCategory")
    WalletSettings = apps.get_model("calculadora", "PersonalWalletSettings")
    WalletCategory = apps.get_model("calculadora", "PersonalExpenseCategory")
    WalletMovement = apps.get_model("calculadora", "PersonalWalletMovement")

    naif, _ = Business.objects.get_or_create(
        slug="naif",
        defaults={
            "name": "Naif", "tagline": "Empanadas Arabes",
            "unit_singular": "docena", "unit_plural": "docenas", "unit_short": "doc.",
            "color_primary": "#f31313", "color_primary_dark": "#bd0808",
            "color_accent": "#ead36a", "color_accent_soft": "#f7eaa0",
        },
    )
    rodriguez, _ = Business.objects.get_or_create(
        slug="rodriguez",
        defaults={
            "name": "Distribuidora Rodriguez", "tagline": "Avicola y alimentos",
            "unit_singular": "unidad", "unit_plural": "unidades", "unit_short": "un.",
            "color_primary": "#e6531f", "color_primary_dark": "#b73512",
            "color_accent": "#f7b526", "color_accent_soft": "#fff0b8",
            "logo": "calculadora/img/drodriguez.png",
            "notice_text": "TENES UN SALDO VENCIDO DE $30.000, ABONALO PARA SEGUIR TRABAJANDO",
            "notice_link": "https://wa.me/5493574410703?text=Hola%2C%20quiero%20regularizar%20el%20saldo%20vencido%20de%20Distribuidora%20Rodriguez.",
        },
    )
    for username, business in (("dino", naif), ("joel", rodriguez)):
        user = User.objects.filter(username=username).first()
        if user:
            business.members.add(user)

    # Todo lo existente en las tablas ex-Naif es de Naif.
    for model in (Sale, Cost, Client, Product, Category):
        model.objects.filter(business__isnull=True).update(business=naif)

    _copy_rodriguez(apps, rodriguez)

    _merge_clients(apps, naif)
    _link_products(apps, naif, NAIF_PRODUCTS)
    _link_cost_categories(apps, naif, NAIF_COST_CATEGORY_ITEMS, NAIF_FIXED_CATEGORIES)

    _merge_clients(apps, rodriguez)
    _link_products(apps, rodriguez, RODRIGUEZ_PRODUCTS)
    _link_cost_categories(apps, rodriguez, RODRIGUEZ_COST_CATEGORY_ITEMS, RODRIGUEZ_FIXED_CATEGORIES)

    # Billetera: hasta hoy era una sola (compartida); queda en Naif.
    settings_rows = list(WalletSettings.objects.filter(business__isnull=True).order_by("pk"))
    if settings_rows and not WalletSettings.objects.filter(business=naif).exists():
        first = settings_rows.pop(0)
        first.business = naif
        first.save(update_fields=["business"])
    for extra in settings_rows:
        extra.delete()
    WalletCategory.objects.filter(business__isnull=True).update(business=naif)
    WalletMovement.objects.filter(business__isnull=True).update(business=naif)

    missing = {
        "ventas sin cliente": Sale.objects.filter(client_ref__isnull=True).count(),
        "costos sin rubro": Cost.objects.filter(category_ref__isnull=True).count(),
    }
    if any(missing.values()):
        raise RuntimeError(f"Migracion PyMEs incompleta, se cancela sin cambios: {missing}")


class Migration(migrations.Migration):

    dependencies = [
        ("calculadora", "0051_pymes_schema"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
