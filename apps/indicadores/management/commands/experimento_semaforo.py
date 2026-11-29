"""Cronopios: experimentos (cambios que se están probando) del semáforo.

    python manage.py experimento_semaforo --espacio "Cliente" --indicador "Clics" \
        --titulo "Nuevos títulos en el blog" --inicio 2026-11-01 --fin 2026-12-15
    python manage.py experimento_semaforo --espacio "Cliente" --listar
    python manage.py experimento_semaforo --espacio "Cliente" --cerrar ID

Mientras un experimento esté activo, su indicador se muestra en amarillo, salvo que
la caída pase el umbral rojo. Al cerrarlo se calcula el resultado contra su línea base.
"""

import datetime as dt

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from apps.indicadores import servicios
from apps.indicadores.models import Experimento
from apps.indicadores.util import resolver_espacio, resolver_indicador


def _fecha(texto, campo):
    try:
        return dt.date.fromisoformat(texto)
    except ValueError:
        raise CommandError(f"{campo} debe ser AAAA-MM-DD.") from None


class Command(BaseCommand):
    help = "Crea, lista o cierra experimentos del semáforo."

    def add_arguments(self, p):
        p.add_argument("--espacio", required=True)
        p.add_argument("--indicador")
        p.add_argument("--titulo")
        p.add_argument("--descripcion", default="")
        p.add_argument("--inicio")
        p.add_argument("--fin")
        p.add_argument("--base", type=float, help="Línea base (si no, se calcula con los datos previos al inicio).")
        p.add_argument("--listar", action="store_true")
        p.add_argument("--cerrar", metavar="ID")

    def handle(self, *args, **o):
        ws = resolver_espacio(o["espacio"])
        if o["listar"]:
            for e in Experimento.objects.filter(indicador__workspace=ws).select_related("indicador"):
                self.stdout.write(
                    f"{e.id}  [{e.get_estado_display()}] {e.titulo} · {e.indicador.nombre} · desde {e.fecha_inicio}"
                )
            return
        if o["cerrar"]:
            exp = (
                Experimento.objects.filter(id=o["cerrar"], indicador__workspace=ws).select_related("indicador").first()
            )
            if exp is None:
                raise CommandError("No existe ese experimento en este cliente.")
            if exp.estado == Experimento.Estado.CERRADO:
                raise CommandError("Ese experimento ya está cerrado.")
            servicios.cerrar_experimento(exp)
            self.stdout.write(f"Experimento «{exp.titulo}» cerrado. {servicios.texto_resultado(exp)}")
            return
        if not (o["indicador"] and o["titulo"] and o["inicio"]):
            raise CommandError("Para crear un experimento hacen falta --indicador, --titulo e --inicio.")
        exp = Experimento(
            indicador=resolver_indicador(ws, o["indicador"]),
            titulo=o["titulo"],
            descripcion=o["descripcion"],
            fecha_inicio=_fecha(o["inicio"], "--inicio"),
            fecha_fin_prevista=_fecha(o["fin"], "--fin") if o["fin"] else None,
            linea_base=o["base"],
        )
        try:
            exp.full_clean(exclude=["linea_base"])
        except ValidationError as exc:
            raise CommandError("; ".join(exc.messages)) from exc
        exp.save()
        base = (
            f"línea base {servicios.fmt(exp.linea_base)}"
            if exp.linea_base is not None
            else "sin línea base (faltaban datos previos)"
        )
        self.stdout.write(f"Experimento «{exp.titulo}» creado (id {exp.id}); {base}.")
