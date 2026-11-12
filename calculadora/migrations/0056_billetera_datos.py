"""Billetera: datos iniciales para lo que ya existe.

- Categorias de ingreso (antes los ingresos usaban categorias de gasto).
- Los movimientos existentes sin cuenta quedan en una cuenta "Efectivo".
"""

from django.db import migrations

INCOME_CATEGORIES = [
    ("Retiro del negocio", "#087443"),
    ("Sueldo", "#15803d"),
    ("Alquileres cobrados", "#0e7490"),
    ("Otros ingresos", "#776b5e"),
]


def forwards(apps, schema_editor):
    Business = apps.get_model("calculadora", "PymeBusiness")
    Category = apps.get_model("calculadora", "PersonalExpenseCategory")
    Account = apps.get_model("calculadora", "PersonalAccount")
    Movement = apps.get_model("calculadora", "PersonalWalletMovement")

    for business in Business.objects.all():
        if Category.objects.filter(business=business).exists():
            for name, color in INCOME_CATEGORIES:
                Category.objects.get_or_create(business=business, name=name, defaults={"kind": "income", "color": color})
        orphan = Movement.objects.filter(business=business, account__isnull=True)
        if orphan.exists():
            account, _ = Account.objects.get_or_create(business=business, name="Efectivo", defaults={"kind": "cash"})
            orphan.update(account=account)


class Migration(migrations.Migration):

    dependencies = [
        ("calculadora", "0055_billetera_cuentas_metas"),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
