"""Novedades del sistema para Caseritas: se muestran una sola vez a cada usuario al entrar al ERP.

Solo crea el aviso (idempotente). No toca otros datos. Se edita o desactiva desde Django Admin.
"""

from django.db import migrations

TITLE = "¡Tu sistema se actualizó!"
BODY = """Ventas: podés cobrar con varios medios de pago a la vez (efectivo + transferencia). Lo que falte queda en la cuenta corriente del cliente.
Clientes: nuevo botón Contactar para cobrar el saldo o escribirle por WhatsApp. Tocando el nombre ves su estado de cuenta.
Compras: nueva pestaña Compra en Carga diaria, con forma de pago. Lo que quede sin pagar se anota como deuda con el proveedor.
Proveedores: nueva pestaña con deudas, pagos y a quién le comprás más barato.
Recetas y producción: cargá la receta de lo que elaborás y registrá cada tanda. Descuenta los ingredientes y calcula tu margen real.
Productos: filtros, orden por columna y botón Promocionar para mandar ofertas por WhatsApp.
Mi web: tu página con productos y pedidos por WhatsApp, lista para la bio de Instagram.
Papelera: ahora podés eliminar definitivamente lo que ya no sirve."""


def forwards(apps, schema_editor):
    Business = apps.get_model("calculadora", "PymeBusiness")
    Announcement = apps.get_model("calculadora", "PymeAnnouncement")
    business = Business.objects.filter(slug="caseritas").first()
    if business is None:
        return
    Announcement.objects.get_or_create(business=business, title=TITLE, defaults={"body": BODY, "active": True})


class Migration(migrations.Migration):
    dependencies = [
        ("calculadora", "0065_pagos_mixtos_y_novedades"),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
