import uuid

from django.core.management.base import CommandError

from apps.workspaces.models import Workspace


def resolver_espacio(texto: str) -> Workspace:
    """Espacio de trabajo por nombre (sin distinguir mayúsculas) o por id."""
    try:
        candidatos = Workspace.objects.filter(id=uuid.UUID(texto))
    except ValueError:
        candidatos = Workspace.objects.filter(name__iexact=texto)
    candidatos = list(candidatos[:2])
    if not candidatos:
        raise CommandError(f"No encuentro el espacio «{texto}».")
    if len(candidatos) > 1:
        raise CommandError(f"Hay más de un espacio llamado «{texto}»: usa su id.")
    return candidatos[0]


def resolver_indicador(workspace, nombre: str):
    from .models import Indicador

    try:
        return Indicador.objects.get(workspace=workspace, nombre__iexact=nombre)
    except Indicador.DoesNotExist:
        raise CommandError(f"No existe el indicador «{nombre}» en {workspace.name}.") from None
