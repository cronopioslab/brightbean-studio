from django.contrib import admin, messages

from . import servicios
from .models import ConfigSemaforo, Experimento, Indicador, PuntoIndicador


@admin.register(Indicador)
class IndicadorAdmin(admin.ModelAdmin):
    list_display = ("nombre", "workspace", "fuente", "sentido_bueno", "umbral_amarillo", "umbral_rojo", "configurado")
    list_filter = ("fuente", "configurado", "workspace")
    search_fields = ("nombre", "metrica", "workspace__name")


@admin.register(PuntoIndicador)
class PuntoIndicadorAdmin(admin.ModelAdmin):
    list_display = ("indicador", "fecha", "valor")
    list_filter = ("indicador__workspace",)
    date_hierarchy = "fecha"


@admin.action(description="Cerrar los experimentos elegidos y calcular su resultado")
def cerrar_experimentos(modeladmin, request, queryset):
    for exp in queryset.filter(estado=Experimento.Estado.ACTIVO):
        servicios.cerrar_experimento(exp)
        messages.info(request, f"«{exp.titulo}»: {servicios.texto_resultado(exp)}")


@admin.register(Experimento)
class ExperimentoAdmin(admin.ModelAdmin):
    list_display = ("titulo", "indicador", "fecha_inicio", "fecha_fin_prevista", "estado", "resultado")
    list_filter = ("estado", "indicador__workspace")
    search_fields = ("titulo", "indicador__nombre")
    actions = [cerrar_experimentos]
    readonly_fields = ("fecha_cierre", "valor_final", "cambio_final_pct", "resultado")


@admin.register(ConfigSemaforo)
class ConfigSemaforoAdmin(admin.ModelAdmin):
    list_display = ("workspace", "semaforo_completo_al_cliente")
