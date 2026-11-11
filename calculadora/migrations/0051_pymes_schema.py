"""ERP PyMEs, paso 1/3: esquema.

- Crea PymeBusiness (multi-negocio) y renombra los modelos Naif* a Pyme* conservando los datos.
- Agrega columnas nuevas como NULL; la migracion 0052 las completa y la 0053 las vuelve obligatorias.
"""

import django.db.models.deletion
import django.db.models.functions.text
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("calculadora", "0050_company_sector_secondary_alter_company_sector"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="PymeBusiness",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("slug", models.SlugField(max_length=40, unique=True)),
                ("name", models.CharField(max_length=80)),
                ("tagline", models.CharField(blank=True, default="", max_length=120)),
                ("unit_singular", models.CharField(default="unidad", max_length=30)),
                ("unit_plural", models.CharField(default="unidades", max_length=30)),
                ("unit_short", models.CharField(default="un.", max_length=10)),
                ("color_primary", models.CharField(default="#f31313", max_length=20)),
                ("color_primary_dark", models.CharField(default="#bd0808", max_length=20)),
                ("color_accent", models.CharField(default="#ead36a", max_length=20)),
                ("color_accent_soft", models.CharField(default="#f7eaa0", max_length=20)),
                ("logo", models.CharField(blank=True, default="", help_text="Ruta dentro de static, ej: calculadora/img/dnaif.png. Vacio = logo de texto.", max_length=200)),
                ("notice_text", models.TextField(blank=True, default="", help_text="Aviso que se muestra al entrar (vacio = sin aviso).")),
                ("notice_link", models.URLField(blank=True, default="")),
                ("active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("members", models.ManyToManyField(blank=True, help_text="Usuarios que pueden entrar a este ERP.", related_name="pyme_businesses", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["name"], "verbose_name": "PyME negocio", "verbose_name_plural": "PyME negocios"},
        ),
        # --- Renombres (conservan tablas y datos) ---
        migrations.RenameModel(old_name="NaifClient", new_name="PymeClient"),
        migrations.RenameModel(old_name="NaifProduct", new_name="PymeProduct"),
        migrations.RenameModel(old_name="NaifCostCategory", new_name="PymeCostCategory"),
        migrations.RenameModel(old_name="NaifCostItem", new_name="PymeCostItem"),
        migrations.RenameModel(old_name="NaifSale", new_name="PymeSale"),
        migrations.RenameModel(old_name="NaifCost", new_name="PymeCost"),
        # --- Clientes / productos / rubros: unicidad pasa a ser por negocio (en 0053) ---
        migrations.AlterField(model_name="pymeclient", name="name", field=models.CharField(max_length=120)),
        migrations.AddField(
            model_name="pymeclient", name="business",
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, related_name="clients", to="calculadora.pymebusiness"),
        ),
        migrations.AlterField(model_name="pymeproduct", name="code", field=models.CharField(max_length=24)),
        migrations.AddField(
            model_name="pymeproduct", name="business",
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, related_name="products", to="calculadora.pymebusiness"),
        ),
        migrations.AddField(
            model_name="pymeproduct", name="counts_as_unit",
            field=models.BooleanField(default=True, help_text="Desmarcar para cargos que no son mercaderia (ej: envio): no suman docenas/unidades vendidas."),
        ),
        migrations.AlterField(model_name="pymecostcategory", name="name", field=models.CharField(max_length=80)),
        migrations.AddField(
            model_name="pymecostcategory", name="business",
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, related_name="cost_categories", to="calculadora.pymebusiness"),
        ),
        migrations.AddField(
            model_name="pymecostcategory", name="cost_type",
            field=models.CharField(choices=[("variable", "Variable (crece con la produccion)"), ("fixed", "Fijo (se paga igual vendas o no)")], default="variable", max_length=10),
        ),
        # --- Ventas ---
        migrations.AddField(
            model_name="pymesale", name="business",
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, related_name="sales", to="calculadora.pymebusiness"),
        ),
        migrations.AddField(
            model_name="pymesale", name="client_ref",
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.PROTECT, related_name="sales", to="calculadora.pymeclient"),
        ),
        migrations.AddField(
            model_name="pymesale", name="product_ref",
            field=models.ForeignKey(null=True, blank=True, on_delete=django.db.models.deletion.PROTECT, related_name="sales", to="calculadora.pymeproduct"),
        ),
        migrations.AddField(model_name="pymesale", name="deleted_at", field=models.DateTimeField(blank=True, db_index=True, null=True)),
        migrations.AddField(
            model_name="pymesale", name="deleted_by",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name="pymesale", name="updated_at",
            field=models.DateTimeField(auto_now=True, default=django.utils.timezone.now), preserve_default=False,
        ),
        # --- Costos ---
        migrations.AddField(
            model_name="pymecost", name="business",
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, related_name="costs", to="calculadora.pymebusiness"),
        ),
        migrations.AddField(
            model_name="pymecost", name="category_ref",
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.PROTECT, related_name="costs", to="calculadora.pymecostcategory"),
        ),
        migrations.AddField(model_name="pymecost", name="deleted_at", field=models.DateTimeField(blank=True, db_index=True, null=True)),
        migrations.AddField(
            model_name="pymecost", name="deleted_by",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name="pymecost", name="updated_at",
            field=models.DateTimeField(auto_now=True, default=django.utils.timezone.now), preserve_default=False,
        ),
        # --- Modelos nuevos ---
        migrations.CreateModel(
            name="PymePayment",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("deleted_at", models.DateTimeField(blank=True, db_index=True, null=True)),
                ("date", models.DateField(default=django.utils.timezone.localdate)),
                ("amount", models.DecimalField(decimal_places=2, max_digits=14)),
                ("method", models.CharField(choices=[("efectivo", "Efectivo"), ("transferencia", "Transferencia"), ("mercadopago", "Mercado Pago"), ("cheque", "Cheque"), ("otro", "Otro")], default="efectivo", max_length=20)),
                ("notes", models.CharField(blank=True, default="", max_length=240)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("business", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="payments", to="calculadora.pymebusiness")),
                ("client", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="payments", to="calculadora.pymeclient")),
                ("created_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL)),
                ("deleted_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["-date", "-created_at"], "verbose_name": "PyME cobro", "verbose_name_plural": "PyME cobros"},
        ),
        migrations.CreateModel(
            name="PymeSupply",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=120)),
                ("unit", models.CharField(choices=[("kg", "kg"), ("g", "g"), ("l", "litros"), ("u", "unidades"), ("paq", "paquetes"), ("doc", "docenas")], default="kg", max_length=5)),
                ("min_stock", models.DecimalField(decimal_places=3, default=0, max_digits=12)),
                ("active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("business", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="supplies", to="calculadora.pymebusiness")),
            ],
            options={
                "ordering": ["name"], "verbose_name": "PyME insumo", "verbose_name_plural": "PyME insumos",
                "constraints": [models.UniqueConstraint(django.db.models.functions.text.Lower("name"), models.F("business"), name="pymesupply_business_name_ci_uniq")],
            },
        ),
        migrations.CreateModel(
            name="PymeStockMovement",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("deleted_at", models.DateTimeField(blank=True, db_index=True, null=True)),
                ("date", models.DateField(default=django.utils.timezone.localdate)),
                ("kind", models.CharField(choices=[("in", "Entrada (compra)"), ("out", "Consumo"), ("adjust", "Ajuste por conteo")], max_length=10)),
                ("quantity", models.DecimalField(decimal_places=3, max_digits=12)),
                ("notes", models.CharField(blank=True, default="", max_length=240)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("business", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="stock_movements", to="calculadora.pymebusiness")),
                ("cost", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="stock_movements", to="calculadora.pymecost")),
                ("created_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL)),
                ("deleted_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL)),
                ("supply", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="movements", to="calculadora.pymesupply")),
            ],
            options={"ordering": ["-date", "-created_at"], "verbose_name": "PyME movimiento de stock", "verbose_name_plural": "PyME movimientos de stock"},
        ),
        migrations.CreateModel(
            name="PymeAuditLog",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("action", models.CharField(choices=[("create", "Alta"), ("update", "Modificacion"), ("delete", "Borrado"), ("restore", "Restaurado")], max_length=10)),
                ("model_name", models.CharField(max_length=40)),
                ("object_id", models.PositiveBigIntegerField()),
                ("summary", models.CharField(blank=True, default="", max_length=240)),
                ("data", models.JSONField(blank=True, default=dict)),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("business", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="audit_logs", to="calculadora.pymebusiness")),
                ("user", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["-created_at"], "verbose_name": "PyME registro de cambios", "verbose_name_plural": "PyME registro de cambios"},
        ),
        # --- Billetera: pasa a ser por negocio ---
        migrations.AddField(
            model_name="personalwalletsettings", name="business",
            field=models.OneToOneField(null=True, on_delete=django.db.models.deletion.CASCADE, related_name="wallet_settings", to="calculadora.pymebusiness"),
        ),
        migrations.AlterField(model_name="personalexpensecategory", name="name", field=models.CharField(max_length=80)),
        migrations.AddField(
            model_name="personalexpensecategory", name="business",
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, related_name="wallet_categories", to="calculadora.pymebusiness"),
        ),
        migrations.AddField(
            model_name="personalwalletmovement", name="business",
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, related_name="wallet_movements", to="calculadora.pymebusiness"),
        ),
    ]
