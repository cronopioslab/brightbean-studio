"""Qué pestañas del portal del cliente tienen algo que mostrar (así no aparecen vacías)."""

from .models import Indicador, MetricaDiaria


def pestanas_portal(request):
    sesion = getattr(request, "session", None)
    if not sesion or not sesion.get("is_portal_session"):
        return {}
    ws_id = sesion.get("portal_workspace_id")
    if not ws_id:
        return {}
    return {
        "portal_tiene_reportes": Indicador.objects.filter(workspace_id=ws_id, visible_cliente=True).exists(),
        "portal_tiene_metricas": MetricaDiaria.objects.filter(workspace_id=ws_id).exists(),
    }
