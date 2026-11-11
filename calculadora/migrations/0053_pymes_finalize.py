"""ERP PyMEs, paso 3/3: cierre.

- Reemplaza las columnas de texto (cliente, producto, rubro) por las relaciones completadas en 0052.
- Vuelve obligatorios los campos `business` y agrega unicidad por negocio.
- Elimina las tablas Rodriguez* (sus datos ya se copiaron en 0052).
"""

import django.db.models.deletion
import django.db.models.functions.text
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("calculadora", "0052_pymes_data"),
    ]

    operations = [
        # --- Ventas: texto -> FK ---
        migrations.RemoveField(model_name="pymesale", name="client"),
        migrations.RemoveField(model_name="pymesale", name="product_code"),
        migrations.RemoveField(model_name="pymesale", name="product_name"),
        migrations.RenameField(model_name="pymesale", old_name="client_ref", new_name="client"),
        migrations.RenameField(model_name="pymesale", old_name="product_ref", new_name="product"),
        migrations.AlterField(
            model_name="pymesale", name="client",
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="sales", to="calculadora.pymeclient"),
        ),
        # --- Costos: texto -> FK ---
        migrations.RemoveField(model_name="pymecost", name="category"),
        migrations.RenameField(model_name="pymecost", old_name="category_ref", new_name="category"),
        migrations.AlterField(
            model_name="pymecost", name="category",
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="costs", to="calculadora.pymecostcategory"),
        ),
        # --- business obligatorio ---
        migrations.AlterField(
            model_name="pymesale", name="business",
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="sales", to="calculadora.pymebusiness"),
        ),
        migrations.AlterField(
            model_name="pymecost", name="business",
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="costs", to="calculadora.pymebusiness"),
        ),
        migrations.AlterField(
            model_name="pymeclient", name="business",
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="clients", to="calculadora.pymebusiness"),
        ),
        migrations.AlterField(
            model_name="pymeproduct", name="business",
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="products", to="calculadora.pymebusiness"),
        ),
        migrations.AlterField(
            model_name="pymecostcategory", name="business",
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="cost_categories", to="calculadora.pymebusiness"),
        ),
        migrations.AlterField(
            model_name="personalwalletsettings", name="business",
            field=models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name="wallet_settings", to="calculadora.pymebusiness"),
        ),
        migrations.AlterField(
            model_name="personalexpensecategory", name="business",
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="wallet_categories", to="calculadora.pymebusiness"),
        ),
        migrations.AlterField(
            model_name="personalwalletmovement", name="business",
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="wallet_movements", to="calculadora.pymebusiness"),
        ),
        # --- Unicidad por negocio e indices ---
        migrations.AddConstraint(
            model_name="pymeclient",
            constraint=models.UniqueConstraint(django.db.models.functions.text.Lower("name"), models.F("business"), name="pymeclient_business_name_ci_uniq"),
        ),
        migrations.AddConstraint(
            model_name="pymeproduct",
            constraint=models.UniqueConstraint(fields=("business", "code"), name="pymeproduct_business_code_uniq"),
        ),
        migrations.AddConstraint(
            model_name="pymecostcategory",
            constraint=models.UniqueConstraint(fields=("business", "name"), name="pymecostcategory_business_name_uniq"),
        ),
        migrations.AddConstraint(
            model_name="personalexpensecategory",
            constraint=models.UniqueConstraint(fields=("business", "name"), name="personalexpensecategory_business_name_uniq"),
        ),
        migrations.AddIndex(model_name="pymesale", index=models.Index(fields=["business", "date"], name="pymesale_business_date_idx")),
        migrations.AddIndex(model_name="pymecost", index=models.Index(fields=["business", "date"], name="pymecost_business_date_idx")),
        # --- Nombres en el admin ---
        migrations.AlterModelOptions(name="pymesale", options={"ordering": ["-date", "-created_at"], "verbose_name": "PyME venta", "verbose_name_plural": "PyME ventas"}),
        migrations.AlterModelOptions(name="pymecost", options={"ordering": ["-date", "-created_at"], "verbose_name": "PyME costo", "verbose_name_plural": "PyME costos"}),
        migrations.AlterModelOptions(name="pymeclient", options={"ordering": ["name"], "verbose_name": "PyME cliente", "verbose_name_plural": "PyME clientes"}),
        migrations.AlterModelOptions(name="pymeproduct", options={"ordering": ["name"], "verbose_name": "PyME producto", "verbose_name_plural": "PyME productos"}),
        migrations.AlterModelOptions(name="pymecostcategory", options={"ordering": ["name"], "verbose_name": "PyME rubro de costo", "verbose_name_plural": "PyME rubros de costo"}),
        migrations.AlterModelOptions(name="pymecostitem", options={"ordering": ["category__name", "name"], "verbose_name": "PyME item de costo", "verbose_name_plural": "PyME items de costo"}),
        migrations.AlterModelOptions(name="personalwalletsettings", options={"verbose_name": "PyME billetera configuracion", "verbose_name_plural": "PyME billetera configuracion"}),
        migrations.AlterModelOptions(name="personalexpensecategory", options={"ordering": ["name"], "verbose_name": "PyME categoria gasto personal", "verbose_name_plural": "PyME categorias gasto personal"}),
        migrations.AlterModelOptions(name="personalwalletmovement", options={"ordering": ["-date", "-created_at"], "verbose_name": "PyME movimiento billetera", "verbose_name_plural": "PyME movimientos billetera"}),
        migrations.AlterModelOptions(name="personalbudget", options={"ordering": ["-year", "-month", "category__name"], "verbose_name": "PyME presupuesto personal", "verbose_name_plural": "PyME presupuestos personales"}),
        # --- Rodriguez ya vive en las tablas Pyme ---
        migrations.DeleteModel(name="RodriguezCostItem"),
        migrations.DeleteModel(name="RodriguezCost"),
        migrations.DeleteModel(name="RodriguezCostCategory"),
        migrations.DeleteModel(name="RodriguezSale"),
        migrations.DeleteModel(name="RodriguezProduct"),
        migrations.DeleteModel(name="RodriguezClient"),
    ]
