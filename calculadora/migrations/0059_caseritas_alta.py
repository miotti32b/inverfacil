"""ERP PyMEs: alta del negocio "caseritas" (produccion y venta de alimentos).

Solo agrega datos: no modifica nada de "naif" ni de "rodriguez". Es idempotente.
Colores tomados del Instagram de la marca (naranja, marron y crema del logo); se cambian desde Django Admin.
Arranca con el asistente de bienvenida pendiente (onboarding_done=False): ahi la duena sube su logo,
ajusta los colores, elige productos del catalogo sugerido y carga precios minorista/mayorista.
Productos pre-cargados de lo que publican (precios en 0). Parte es reventa
(pechuga, pata muslo, huevos, merluza, papas) y parte se elabora (milanesas, nuggets, hamburguesas).
Los miembros (usuarios con acceso) se asignan desde Django Admin.
"""

from django.db import migrations


COST_CATEGORY_ITEMS = {
    "MERCADERIA REVENTA": ["POLLO", "PECHUGA", "PATA MUSLO", "HUEVOS (MAPLE)", "MERLUZA", "PAPAS CONGELADAS"],
    "MATERIA PRIMA": ["PAN RALLADO", "HUEVOS", "HARINA", "AVENA", "ESPINACA", "CALABAZA", "MORRON", "CONDIMENTOS", "ACEITE"],
    "PACKAGING": ["BOLSAS", "BANDEJAS", "FILM", "ETIQUETAS"],
    "FRIO": ["HIELO", "MANTENIMIENTO FREEZER"],
    "LOGISTICA": ["COMBUSTIBLE", "ENVIO"],
    "SERVICIOS": ["LUZ", "GAS", "INTERNET"],
    "LIMPIEZA": ["DETERGENTE", "LAVANDINA"],
    "SUELDOS": ["AYUDANTE"],
    "OTRO": ["Costo general"],
}
FIXED_CATEGORIES = {"SERVICIOS", "SUELDOS", "OTRO"}

PRODUCTS = [
    ("milanesas-pollo", "Milanesas de pollo", "kg"),
    ("nuggets", "Nuggets de pollo", "kg"),
    ("hamb-espinaca", "Hamburguesas de espinaca y pechuga", "u"),
    ("hamb-calabaza", "Hamburguesas de calabaza, morron y pollo", "u"),
    ("pechuga", "Pechuga fresca", "kg"),
    ("pata-muslo", "Pata muslo", "kg"),
    ("merluza", "Filet de merluza", "kg"),
    ("papas", "Papas congeladas", "kg"),
    ("maple", "Maple de huevos x30", "u"),
]


def forwards(apps, schema_editor):
    Business = apps.get_model("calculadora", "PymeBusiness")
    Category = apps.get_model("calculadora", "PymeCostCategory")
    Item = apps.get_model("calculadora", "PymeCostItem")
    Product = apps.get_model("calculadora", "PymeProduct")

    business, _ = Business.objects.get_or_create(
        slug="caseritas",
        defaults={
            "name": "Caseritas",
            "tagline": "De nuestra cocina a tu mesa",
            "unit_singular": "unidad",
            "unit_plural": "unidades",
            "unit_short": "un.",
            "color_primary": "#c4561a",       # naranja de los carteles
            "color_primary_dark": "#3e2417",  # marron del logo
            "color_accent": "#f2b36b",        # durazno
            "color_accent_soft": "#f7ead6",   # crema del fondo del logo
            "active": True,
            "onboarding_done": False,
        },
    )

    for name, items in COST_CATEGORY_ITEMS.items():
        category, _ = Category.objects.get_or_create(
            business=business, name=name,
            defaults={"cost_type": "fixed" if name in FIXED_CATEGORIES else "variable"},
        )
        for item in items:
            Item.objects.get_or_create(category=category, name=item)

    for code, name, unit in PRODUCTS:
        Product.objects.get_or_create(business=business, code=code, defaults={"name": name, "sale_unit": unit})
    Product.objects.get_or_create(
        business=business, code="envio",
        defaults={"name": "Envio", "counts_as_unit": False},
    )


class Migration(migrations.Migration):
    dependencies = [
        ("calculadora", "0058_marca_y_listas_de_precios"),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
