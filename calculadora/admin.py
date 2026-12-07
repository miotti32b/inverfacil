from django.contrib import admin
from django.contrib import messages
from django.utils.crypto import get_random_string

from .models import (
    CarreraRata,
    ClientePerfil,
    DiagnosticoFinanciero,
    Player,
    PlayerResult,
    Scenario,
    QuizQuestion,
    QuizOption,
    QuizParticipacion,
    Plan,
    Subscripcion,
    PromoCode,
    MercadoPagoPayment,
    Company,
    CompanyIpoComment,
    CompanyValuationReview,
    Portfolio,
    Transaction,
    PymeBusiness,
    PymeSale,
    PymeCost,
    PymeCostCategory,
    PymeCostItem,
    PymeProduct,
    PymeClient,
    PymeAnnouncement,
    PymeOrder,
    PymeSupplierPayment,
    PymePayment,
    PymeSupply,
    PymeStockMovement,
    PymeAuditLog,
    PymeFeedback,
    PersonalWalletSettings,
    PersonalAccount,
    PersonalTransfer,
    PersonalInstallmentPlan,
    PersonalRecurring,
    PersonalGoal,
    PersonalGoalContribution,
    PersonalExpenseCategory,
    PersonalWalletMovement,
    PersonalBudget,
    BlueDollarRate,
)

# =========================
# PERFIL CLIENTE
# =========================
@admin.register(ClientePerfil)
class ClientePerfilAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "edad",
        "plan_actual",
        "diagnosticos_realizados",
        "quiz_score_total",
        "total_referred",
        "referral_earnings",
        "referral_commission_paid",
    )
    search_fields = ("user__username", "user__email", "referral_code")
    list_filter = ("plan_activo",)
    readonly_fields = ("referral_code", "creado_en", "actualizado_en")

    def plan_actual(self, obj):
        if not obj.plan_activo:
            return "Sin plan"
        if obj.plan_activo == 1:
            return "Basico / gratis"
        plan = Plan.objects.filter(id=obj.plan_activo).first()
        return plan.nombre if plan else f"Plan desconocido #{obj.plan_activo}"

    plan_actual.short_description = "Plan activo"


# =========================
# DIAGNÓSTICO
# =========================
@admin.register(DiagnosticoFinanciero)
class DiagnosticoFinancieroAdmin(admin.ModelAdmin):
    list_display = ("cliente", "fecha", "estado_financiero", "estabilidad_laboral", "conocimiento_financiero", "confianza_sistema", "perfil_asignado")
    search_fields = ("cliente__user__username",)
    list_filter = ("fecha", "estado_financiero", "estabilidad_laboral", "conocimiento_financiero", "confianza_sistema")


# =========================
# MODELOS SIMPLES
# =========================
admin.site.register(CarreraRata)
admin.site.register(Player)
admin.site.register(PlayerResult)
admin.site.register(Scenario)
admin.site.register(QuizQuestion)
admin.site.register(QuizOption)
admin.site.register(QuizParticipacion)


@admin.register(Company)
class CompanyAdmin(admin.ModelAdmin):
    list_display = ("display_name", "ticker", "sector", "current_price", "last_noise_percent", "traded_volume", "is_anonymous", "quote_reason")
    list_filter = ("sector", "is_anonymous", "quote_reason")
    search_fields = ("name",)
    readonly_fields = ("valuation_initial", "previous_price", "current_price", "last_noise_percent")


@admin.register(Portfolio)
class PortfolioAdmin(admin.ModelAdmin):
    list_display = ("user", "cash_balance", "updated_at")
    search_fields = ("user__username", "user__email")


@admin.register(Transaction)
class TransactionAdmin(admin.ModelAdmin):
    list_display = ("user", "company", "type", "quantity", "price_at_transaction", "timestamp")
    list_filter = ("type", "company", "timestamp")
    search_fields = ("user__username", "company__name")


@admin.register(CompanyIpoComment)
class CompanyIpoCommentAdmin(admin.ModelAdmin):
    list_display = ("alias", "update", "user", "created_at")
    search_fields = ("alias", "body", "user__username", "update__title")


@admin.register(CompanyValuationReview)
class CompanyValuationReviewAdmin(admin.ModelAdmin):
    list_display = ("company", "requested_by", "perceived_value", "status", "created_at")
    list_filter = ("status", "created_at")
    search_fields = ("company__name", "requested_by__username", "reason", "internal_notes")


# =========================
# PROMO CODES
# =========================
@admin.register(PromoCode)
class PromoCodeAdmin(admin.ModelAdmin):
    list_display = (
        "code",
        "plan",
        "used_count",
        "max_uses",
        "is_available",
    )
    list_filter = ("plan",)
    search_fields = ("code",)
    readonly_fields = ("used_count",)

    def is_available(self, obj):
        return obj.can_use()

    is_available.boolean = True
    is_available.short_description = "Disponible"


# =========================
# ACCIÓN MASIVA PARA PLANES
# =========================
@admin.action(description="Generar códigos masivos")
def generar_codigos_masivos(modeladmin, request, queryset):
    cantidad = int(request.POST.get("cantidad", 10))
    prefijo = request.POST.get("prefijo", "MASIVO")

    creados = 0

    for plan in queryset:
        for _ in range(cantidad):
            code = f"{prefijo}-{plan.id}-{get_random_string(6).upper()}"
            PromoCode.objects.create(
                code=code,
                plan=plan,
                max_uses=1,
            )
            creados += 1

    messages.success(
        request,
        f"✅ Se generaron {creados} códigos correctamente"
    )


# =========================
# PLANES
# =========================
@admin.register(Plan)
class PlanAdmin(admin.ModelAdmin):
    list_display = ("id", "nombre", "precio")
    actions = [generar_codigos_masivos]


# =========================
# SUBSCRIPCIONES
# =========================
@admin.register(Subscripcion)
class SubscripcionAdmin(admin.ModelAdmin):
    list_display = ("usuario", "plan", "estado", "preapproval_id", "actualizado_en")
    search_fields = ("usuario__username", "usuario__email")
    list_filter = ("estado", "plan")


@admin.register(MercadoPagoPayment)
class MercadoPagoPaymentAdmin(admin.ModelAdmin):
    list_display = ("payment_id", "status", "user", "plan_id", "external_reference", "created_at")
    search_fields = ("payment_id", "external_reference", "user__username", "user__email")
    list_filter = ("status", "created_at")
    readonly_fields = ("payment_id", "status", "external_reference", "raw", "user", "plan_id", "created_at")


class SoftDeleteAdminMixin:
    """Muestra tambien lo que esta en la papelera y permite restaurarlo."""

    actions = ["restore_selected"]

    def get_queryset(self, request):
        return self.model.all_objects.all()

    @admin.action(description="Restaurar seleccionados (sacar de la papelera)")
    def restore_selected(self, request, queryset):
        restored = queryset.filter(deleted_at__isnull=False).update(deleted_at=None, deleted_by=None)
        self.message_user(request, f"{restored} registros restaurados.")


@admin.register(PymeBusiness)
class PymeBusinessAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "unit_plural", "active", "member_list")
    list_filter = ("active",)
    search_fields = ("name", "slug")
    filter_horizontal = ("members", "readonly_members")
    readonly_fields = ("created_at",)
    fieldsets = (
        (None, {"fields": ("name", "slug", "tagline", "active", "onboarding_done", "members", "readonly_members")}),
        ("Unidad de venta", {"fields": ("unit_singular", "unit_plural", "unit_short")}),
        ("Marca", {"fields": ("logo", "color_primary", "color_primary_dark", "color_accent", "color_accent_soft")}),
        ("Aviso al entrar", {"fields": ("notice_text", "notice_link", "notice_deadline")}),
        ("WhatsApp", {"fields": ("wa_payment_info", "wa_offer_message")}),
        ("Pagina web", {"fields": ("web_enabled", "whatsapp_phone", "instagram", "web_description", "web_delivery_text", "web_show_prices")}),
        (None, {"fields": ("created_at",)}),
    )

    @admin.display(description="Miembros")
    def member_list(self, obj):
        return ", ".join(obj.members.values_list("username", flat=True)) or "-"


@admin.register(PymeSale)
class PymeSaleAdmin(SoftDeleteAdminMixin, admin.ModelAdmin):
    list_display = ("date", "business", "client", "product", "quantity", "unit_price", "total", "paid", "deleted_at")
    list_filter = ("business", "paid", ("deleted_at", admin.EmptyFieldListFilter), "date")
    search_fields = ("client__name", "product__name", "notes", "import_key")
    autocomplete_fields = ("client", "product")
    readonly_fields = ("created_at", "updated_at", "import_key", "total")
    list_select_related = ("business", "client", "product")


@admin.register(PymeCost)
class PymeCostAdmin(SoftDeleteAdminMixin, admin.ModelAdmin):
    list_display = ("date", "business", "category", "item", "supplier", "amount", "paid", "deleted_at")
    list_filter = ("business", "category", "paid", ("deleted_at", admin.EmptyFieldListFilter), "date")
    search_fields = ("item", "supplier", "notes", "import_key")
    readonly_fields = ("created_at", "updated_at", "import_key")
    list_select_related = ("business", "category")


@admin.register(PymePayment)
class PymePaymentAdmin(SoftDeleteAdminMixin, admin.ModelAdmin):
    list_display = ("date", "business", "client", "amount", "method", "deleted_at")
    list_filter = ("business", "method", "date")
    search_fields = ("client__name", "notes")
    autocomplete_fields = ("client",)
    readonly_fields = ("created_at",)


@admin.register(PymeProduct)
class PymeProductAdmin(admin.ModelAdmin):
    list_display = ("name", "business", "code", "suggested_price", "counts_as_unit", "active")
    list_filter = ("business", "active", "counts_as_unit")
    search_fields = ("name", "code")
    readonly_fields = ("created_at",)


@admin.register(PymeClient)
class PymeClientAdmin(admin.ModelAdmin):
    list_display = ("name", "business", "price_list", "phone", "current_price", "active")
    list_filter = ("business", "active", "price_list")
    search_fields = ("name", "phone")
    readonly_fields = ("created_at",)


@admin.register(PymeAnnouncement)
class PymeAnnouncementAdmin(admin.ModelAdmin):
    list_display = ("title", "business", "active", "created_at")
    list_filter = ("business", "active")
    filter_horizontal = ("seen_by",)


@admin.register(PymeSupplierPayment)
class PymeSupplierPaymentAdmin(admin.ModelAdmin):
    list_display = ("date", "business", "supplier", "amount", "method", "deleted_at")
    list_filter = ("business", "method")
    search_fields = ("supplier",)

    def get_queryset(self, request):
        return PymeSupplierPayment.all_objects.select_related("business")


@admin.register(PymeOrder)
class PymeOrderAdmin(admin.ModelAdmin):
    list_display = ("number", "business", "date", "client", "paid", "deleted_at")
    list_filter = ("business", "paid")
    search_fields = ("client__name",)
    readonly_fields = ("created_at",)

    def get_queryset(self, request):
        return PymeOrder.all_objects.select_related("business", "client")


@admin.register(PymeCostCategory)
class PymeCostCategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "business", "cost_type", "active", "show_in_metrics")
    list_editable = ("cost_type",)
    list_filter = ("business", "cost_type", "active", "show_in_metrics")
    search_fields = ("name",)
    readonly_fields = ("created_at",)


@admin.register(PymeCostItem)
class PymeCostItemAdmin(admin.ModelAdmin):
    list_display = ("name", "category", "active")
    list_filter = ("category__business", "active", "category")
    search_fields = ("name", "category__name")
    readonly_fields = ("created_at",)


@admin.register(PymeSupply)
class PymeSupplyAdmin(admin.ModelAdmin):
    list_display = ("name", "business", "unit", "min_stock", "active")
    list_filter = ("business", "active", "unit")
    search_fields = ("name",)
    readonly_fields = ("created_at",)


@admin.register(PymeStockMovement)
class PymeStockMovementAdmin(SoftDeleteAdminMixin, admin.ModelAdmin):
    list_display = ("date", "business", "supply", "kind", "quantity", "cost", "deleted_at")
    list_filter = ("business", "kind", "date")
    search_fields = ("supply__name", "notes")
    readonly_fields = ("created_at",)


@admin.register(PymeAuditLog)
class PymeAuditLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "business", "user", "action", "model_name", "object_id", "summary")
    list_filter = ("business", "action", "model_name")
    search_fields = ("summary",)

    def get_readonly_fields(self, request, obj=None):
        return [field.name for field in self.model._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(PymeFeedback)
class PymeFeedbackAdmin(admin.ModelAdmin):
    list_display = ("created_at", "business", "user", "kind", "page", "short_message", "status", "planned_for")
    list_editable = ("status", "planned_for")
    list_filter = ("business", "status", "kind")
    search_fields = ("message", "response")
    readonly_fields = ("created_at", "updated_at", "user", "page")

    @admin.display(description="Sugerencia")
    def short_message(self, obj):
        return obj.message[:90]


@admin.register(PersonalWalletSettings)
class PersonalWalletSettingsAdmin(admin.ModelAdmin):
    list_display = ("business", "withdrawals_since", "cushion_months", "updated_at")


@admin.register(PersonalAccount)
class PersonalAccountAdmin(admin.ModelAdmin):
    list_display = ("name", "business", "kind", "opening_balance", "active")
    list_filter = ("business", "kind", "active")
    search_fields = ("name",)


@admin.register(PersonalExpenseCategory)
class PersonalExpenseCategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "business", "kind", "active", "color", "created_at")
    list_editable = ("active", "color")
    list_filter = ("business", "kind", "active")
    search_fields = ("name",)
    readonly_fields = ("created_at",)


@admin.register(PersonalWalletMovement)
class PersonalWalletMovementAdmin(SoftDeleteAdminMixin, admin.ModelAdmin):
    list_display = ("date", "business", "kind", "account", "category", "description", "amount", "source", "deleted_at")
    list_filter = ("business", "kind", "account", "category", "source", "date")
    search_fields = ("description", "notes")
    readonly_fields = ("created_at",)


@admin.register(PersonalTransfer)
class PersonalTransferAdmin(SoftDeleteAdminMixin, admin.ModelAdmin):
    list_display = ("date", "business", "from_account", "to_account", "amount_from", "amount_to", "deleted_at")
    list_filter = ("business", "date")


@admin.register(PersonalInstallmentPlan)
class PersonalInstallmentPlanAdmin(admin.ModelAdmin):
    list_display = ("description", "business", "account", "total_amount", "installments", "first_date")
    list_filter = ("business",)


@admin.register(PersonalRecurring)
class PersonalRecurringAdmin(admin.ModelAdmin):
    list_display = ("description", "business", "kind", "amount", "day_of_month", "account", "active")
    list_filter = ("business", "kind", "active")


class PersonalGoalContributionInline(admin.TabularInline):
    model = PersonalGoalContribution
    extra = 0


@admin.register(PersonalGoal)
class PersonalGoalAdmin(admin.ModelAdmin):
    list_display = ("name", "business", "target_amount", "currency", "deadline", "achieved_at", "archived")
    list_filter = ("business", "archived")
    inlines = [PersonalGoalContributionInline]


@admin.register(PersonalBudget)
class PersonalBudgetAdmin(admin.ModelAdmin):
    list_display = ("category", "year", "month", "amount")
    list_filter = ("year", "month", "category")
    search_fields = ("category__name",)


@admin.register(BlueDollarRate)
class BlueDollarRateAdmin(admin.ModelAdmin):
    list_display = ("date", "sell", "buy", "source")
    list_filter = ("source",)
    search_fields = ("date",)
    readonly_fields = ("created_at",)


# =========================
# SOLICITUDES DE ASESORÍA
# =========================
from calculadora.models import SolicitudAsesoria, GiftRequest, ResultadoIA, InscripcionCursoFintech
from django.contrib import admin

@admin.register(GiftRequest)
class GiftRequestAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "nombre_destinatario",
        "telefono_destinatario",
        "plan",
        "pagado",
        "creado_en",
    )
    list_filter = ("pagado", "plan")
    search_fields = ("nombre_destinatario", "telefono_destinatario")
    readonly_fields = ("creado_en",)


@admin.register(SolicitudAsesoria)
class SolicitudAsesoriaAdmin(admin.ModelAdmin):
    list_display = ('nombre', 'email', 'horario_preferido', 'atendida', 'creado_en')
    list_filter = ('atendida', 'creado_en')
    search_fields = ('nombre', 'email', 'cliente__user__username')
    readonly_fields = ('cliente', 'nombre', 'email', 'creado_en')
    
    fieldsets = (
        ('Información del Cliente', {
            'fields': ('cliente', 'nombre', 'email')
        }),
        ('Solicitud', {
            'fields': ('horario_preferido', 'atendida')
        }),
        ('Fecha', {
            'fields': ('creado_en',),
            'classes': ('collapse',)
        }),
    )
    
    actions = ['marcar_como_atendida']
    
    def marcar_como_atendida(self, request, queryset):
        updated = queryset.update(atendida=True)
        self.message_user(request, f"✅ {updated} solicitud(es) marcadas como atendidas")
    
    marcar_como_atendida.short_description = "✅ Marcar como atendida"


# =========================
# INSCRIPCIONES CURSO FINTECH
# =========================
@admin.register(InscripcionCursoFintech)
class InscripcionCursoFintechAdmin(admin.ModelAdmin):
    list_display = ('nombre', 'email', 'edad', 'mes_elegido', 'atendida', 'creado_en')
    list_filter = ('mes_elegido', 'atendida', 'creado_en')
    search_fields = ('nombre', 'email', 'cliente__user__username')
    readonly_fields = ('cliente', 'nombre', 'email', 'edad', 'creado_en')

    fieldsets = (
        ('Información del Alumno', {
            'fields': ('cliente', 'nombre', 'email', 'edad')
        }),
        ('Inscripción', {
            'fields': ('mes_elegido', 'atendida')
        }),
        ('Fecha', {
            'fields': ('creado_en',),
            'classes': ('collapse',)
        }),
    )

    actions = ['marcar_como_atendida']

    def marcar_como_atendida(self, request, queryset):
        updated = queryset.update(atendida=True)
        self.message_user(request, f"✅ {updated} inscripción(es) marcadas como atendidas")

    marcar_como_atendida.short_description = "✅ Marcar como atendida"


# =========================
# RESULTADO IA (DEBUG)
# =========================
@admin.register(ResultadoIA)
class ResultadoIAAdmin(admin.ModelAdmin):
    list_display = ('usuario', 'estado', 'creado_en', 'tiene_metas', 'tiene_acciones', 'tiene_proy')
    search_fields = ('usuario__username',)
    list_filter = ('estado', 'creado_en')
    readonly_fields = ('usuario', 'input_hash', 'creado_en', 'bloque_sesgo_display', 'bloque_accion_display', 'proy_pos_display')
    
    fieldsets = (
        ('Información General', {
            'fields': ('usuario', 'input_hash', 'creado_en', 'estado')
        }),
        ('Contenido IA', {
            'fields': ('bloque_diagnostico', 'bloque_proyeccion')
        }),
        ('Datos Parseables', {
            'fields': ('bloque_sesgo_display', 'bloque_accion_display', 'proy_pos_display'),
            'classes': ('collapse',)
        }),
        ('Metadatos', {
            'fields': ('modelo_ia', 'tokens_usados', 'costo_estimado_usd', 'error_msg'),
            'classes': ('collapse',)
        }),
    )
    
    def tiene_metas(self, obj):
        return bool(obj.bloque_sesgo and len(obj.bloque_sesgo) > 5)
    tiene_metas.boolean = True
    tiene_metas.short_description = "¿Metas?"
    
    def tiene_acciones(self, obj):
        return bool(obj.bloque_accion and len(obj.bloque_accion) > 5)
    tiene_acciones.boolean = True
    tiene_acciones.short_description = "¿Acciones?"
    
    def tiene_proy(self, obj):
        return bool(obj.proy_pos and len(obj.proy_pos) > 0)
    tiene_proy.boolean = True
    tiene_proy.short_description = "¿Proyecciones?"
    
    def bloque_sesgo_display(self, obj):
        return obj.bloque_sesgo[:300] if obj.bloque_sesgo else "❌ VACÍO"
    bloque_sesgo_display.short_description = "Metas (primeros 300 chars)"
    
    def bloque_accion_display(self, obj):
        return obj.bloque_accion[:300] if obj.bloque_accion else "❌ VACÍO"
    bloque_accion_display.short_description = "Acciones (primeros 300 chars)"
    
    def proy_pos_display(self, obj):
        if obj.proy_pos:
            return f"[{len(obj.proy_pos)} valores] {str(obj.proy_pos)[:100]}..."
        return "❌ VACÍO"
    proy_pos_display.short_description = "Proyección Positiva"


# ============================================================
# EL FLETE DE DIBU
# ============================================================

from .models import (  # noqa: E402
    DibuBudget,
    DibuClient,
    DibuCost,
    DibuCostCategory,
    DibuCostItem,
    DibuExpenseCategory,
    DibuFuelLoad,
    DibuHelper,
    DibuQuote,
    DibuServiceType,
    DibuTrip,
    DibuTripHelper,
    DibuVehicle,
    DibuWalletMovement,
    DibuWalletSettings,
)


class DibuTripHelperInline(admin.TabularInline):
    model = DibuTripHelper
    extra = 0


@admin.register(DibuTrip)
class DibuTripAdmin(admin.ModelAdmin):
    list_display = ("date", "client", "service_name", "vehicle", "km", "price", "helpers_cost", "paid")
    list_filter = ("date", "paid", "vehicle", "service_code")
    search_fields = ("client", "origin", "destination", "service_name", "notes")
    readonly_fields = ("created_at",)
    inlines = [DibuTripHelperInline]


@admin.register(DibuVehicle)
class DibuVehicleAdmin(admin.ModelAdmin):
    list_display = ("name", "plate", "kind", "odometer_km", "capacity_kg", "active")
    list_filter = ("kind", "active")
    search_fields = ("name", "plate", "code")
    readonly_fields = ("created_at",)


@admin.register(DibuFuelLoad)
class DibuFuelLoadAdmin(admin.ModelAdmin):
    list_display = ("date", "vehicle", "liters", "amount", "odometer_km", "full_tank", "station")
    list_filter = ("date", "vehicle", "full_tank")
    search_fields = ("station", "notes")
    readonly_fields = ("created_at",)


@admin.register(DibuCost)
class DibuCostAdmin(admin.ModelAdmin):
    list_display = ("date", "category", "item", "vehicle", "supplier", "amount", "paid")
    list_filter = ("date", "category", "vehicle", "paid")
    search_fields = ("item", "supplier", "notes")
    readonly_fields = ("created_at",)


@admin.register(DibuServiceType)
class DibuServiceTypeAdmin(admin.ModelAdmin):
    list_display = ("name", "code", "base_price", "price_per_km", "active")
    list_filter = ("active",)
    search_fields = ("name", "code")
    readonly_fields = ("created_at",)


@admin.register(DibuClient)
class DibuClientAdmin(admin.ModelAdmin):
    list_display = ("name", "phone", "address", "active", "created_at")
    list_filter = ("active",)
    search_fields = ("name", "phone", "address")
    readonly_fields = ("created_at",)


@admin.register(DibuHelper)
class DibuHelperAdmin(admin.ModelAdmin):
    list_display = ("name", "phone", "default_fee", "active")
    list_filter = ("active",)
    search_fields = ("name", "phone")
    readonly_fields = ("created_at",)


@admin.register(DibuQuote)
class DibuQuoteAdmin(admin.ModelAdmin):
    list_display = ("date", "client", "service_name", "km", "price")
    list_filter = ("date",)
    search_fields = ("client", "phone", "origin", "destination")
    readonly_fields = ("created_at",)


@admin.register(DibuCostCategory)
class DibuCostCategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "active", "show_in_metrics", "created_at")
    list_filter = ("active", "show_in_metrics")
    search_fields = ("name",)
    readonly_fields = ("created_at",)


@admin.register(DibuCostItem)
class DibuCostItemAdmin(admin.ModelAdmin):
    list_display = ("name", "category", "active", "created_at")
    list_filter = ("active", "category")
    search_fields = ("name", "category__name")
    readonly_fields = ("created_at",)


@admin.register(DibuWalletMovement)
class DibuWalletMovementAdmin(admin.ModelAdmin):
    list_display = ("date", "kind", "category", "description", "amount", "source")
    list_filter = ("date", "kind", "category", "source")
    search_fields = ("description", "notes", "payment_method")
    readonly_fields = ("created_at",)


@admin.register(DibuExpenseCategory)
class DibuExpenseCategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "color", "active", "created_at")
    list_filter = ("active",)
    search_fields = ("name",)
    readonly_fields = ("created_at",)


@admin.register(DibuBudget)
class DibuBudgetAdmin(admin.ModelAdmin):
    list_display = ("category", "year", "month", "amount")
    list_filter = ("year", "month", "category")


@admin.register(DibuWalletSettings)
class DibuWalletSettingsAdmin(admin.ModelAdmin):
    list_display = ("display_currency", "investment_suggestion_percent", "updated_at")
