"""Vistas INTERNAS del semáforo (el cliente lo ve desde el portal, ver client_portal)."""

import datetime as dt

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_GET

from apps.members.models import WorkspaceMembership
from apps.workspaces.models import Workspace

from . import servicios
from .models import ConfigSemaforo, Experimento

COLORES_ORDEN = (servicios.ROJO, servicios.AMARILLO, servicios.GRIS, servicios.VERDE)


def _workspace_interno(request, workspace_id):
    """Solo el equipo: un miembro con rol de cliente no ve el semáforo interno."""
    workspace = get_object_or_404(Workspace, id=workspace_id)
    membership = WorkspaceMembership.objects.filter(user=request.user, workspace=workspace).first()
    if membership is None or membership.workspace_role == WorkspaceMembership.WorkspaceRole.CLIENT:
        raise PermissionDenied("No tienes acceso al semáforo de este cliente.")
    return workspace


@login_required
@require_GET
def semaforo_workspace(request, workspace_id):
    workspace = _workspace_interno(request, workspace_id)
    hoy = servicios.hoy_del_cliente(workspace)
    evaluaciones = servicios.evaluar_workspace(workspace, hoy)
    activos = Experimento.objects.filter(
        indicador__workspace=workspace, estado=Experimento.Estado.ACTIVO
    ).select_related("indicador")
    cerrados = [
        {"experimento": e, "texto": servicios.texto_resultado(e)}
        for e in Experimento.objects.filter(
            indicador__workspace=workspace,
            estado=Experimento.Estado.CERRADO,
            fecha_cierre__gte=hoy - dt.timedelta(days=90),
        ).select_related("indicador")
    ]
    config = ConfigSemaforo.objects.filter(workspace=workspace).first()
    return render(
        request,
        "indicadores/semaforo.html",
        {
            "workspace": workspace,
            "evaluaciones": [_fila(e) for e in evaluaciones],
            "conteo": _conteo(evaluaciones),
            "activos": activos,
            "cerrados": cerrados,
            "cliente_ve_todo": bool(config and config.semaforo_completo_al_cliente),
            "hoy": hoy,
        },
    )


@login_required
@require_GET
def semaforo_agencia(request):
    """Todos los clientes del usuario, el que más atención pide primero."""
    memberships = (
        WorkspaceMembership.objects.filter(user=request.user, workspace__is_archived=False)
        .exclude(workspace_role=WorkspaceMembership.WorkspaceRole.CLIENT)
        .select_related("workspace")
    )
    filas = []
    for m in memberships:
        evs = servicios.evaluar_workspace(m.workspace)
        conteo = _conteo(evs)
        peor = next((c for c in COLORES_ORDEN if conteo[c]), None)
        filas.append({"workspace": m.workspace, "conteo": conteo, "peor": peor, "total": len(evs)})
    filas.sort(key=lambda f: (servicios.ORDEN.get(f["peor"], 9), f["workspace"].name.lower()))
    return render(request, "indicadores/agencia.html", {"filas": filas})


def _conteo(evaluaciones):
    conteo = dict.fromkeys(COLORES_ORDEN, 0)
    for e in evaluaciones:
        conteo[e.color] += 1
    return conteo


def _fila(e):
    ind = e.indicador
    return {
        "e": e,
        "valor": servicios.fmt(e.valor_actual),
        "anterior": servicios.fmt(e.valor_anterior),
        "cambio": "—" if e.cambio_pct is None else f"{e.cambio_pct:+.0f}%",
        "cambio_base": "" if e.cambio_base_pct is None else f"{e.cambio_base_pct:+.0f}% vs. base",
        "ventana": ind.ventana_dias,
        "cerrado_texto": servicios.texto_resultado(e.experimento_cerrado) if e.experimento_cerrado else "",
    }
