"""Descarta las filas "total sin empleados ni mari" importadas del Excel de costos de Naif.

Eran subtotales diarios de la planilla, no gastos: sumarlos duplicaba costos.
Se mandan a la papelera (deleted_at), no se borran: se pueden restaurar desde el admin.
"""

from django.db import migrations
from django.db.models import Q
from django.utils import timezone

SUBTOTAL = Q(category__name__istartswith="total") | Q(item__istartswith="total sin")


def forwards(apps, schema_editor):
    Business = apps.get_model("calculadora", "PymeBusiness")
    Cost = apps.get_model("calculadora", "PymeCost")
    Category = apps.get_model("calculadora", "PymeCostCategory")
    naif = Business.objects.filter(slug="naif").first()
    if not naif:
        return
    Cost.objects.filter(business=naif, deleted_at__isnull=True).filter(SUBTOTAL).update(deleted_at=timezone.now())
    Category.objects.filter(business=naif, name__istartswith="total").update(active=False, show_in_metrics=False)


def backwards(apps, schema_editor):
    Business = apps.get_model("calculadora", "PymeBusiness")
    Cost = apps.get_model("calculadora", "PymeCost")
    Category = apps.get_model("calculadora", "PymeCostCategory")
    naif = Business.objects.filter(slug="naif").first()
    if not naif:
        return
    Cost.objects.filter(business=naif, deleted_at__isnull=False).filter(SUBTOTAL).update(deleted_at=None)
    Category.objects.filter(business=naif, name__istartswith="total").update(active=True, show_in_metrics=True)


class Migration(migrations.Migration):

    dependencies = [
        ("calculadora", "0053_pymes_finalize"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
