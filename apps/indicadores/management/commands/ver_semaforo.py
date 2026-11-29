"""Cronopios: muestra el semáforo de un cliente en la terminal.

python manage.py ver_semaforo --espacio "Cliente" [--fecha 2026-11-29]
"""

import datetime as dt

from django.core.management.base import BaseCommand, CommandError

from apps.indicadores import servicios
from apps.indicadores.util import resolver_espacio


class Command(BaseCommand):
    help = "Muestra el semáforo de atención de un cliente, lo más urgente primero."

    def add_arguments(self, p):
        p.add_argument("--espacio", required=True)
        p.add_argument("--fecha", help="Calcular como si hoy fuera esta fecha (AAAA-MM-DD).")

    def handle(self, *args, **o):
        ws = resolver_espacio(o["espacio"])
        try:
            hoy = dt.date.fromisoformat(o["fecha"]) if o["fecha"] else None
        except ValueError:
            raise CommandError("--fecha debe ser AAAA-MM-DD.") from None
        evs = servicios.evaluar_workspace(ws, hoy)
        if not evs:
            self.stdout.write(f"{ws.name} no tiene indicadores.")
            return
        for e in evs:
            cambio = "—" if e.cambio_pct is None else f"{e.cambio_pct:+.0f}%"
            self.stdout.write(f"[{e.color.upper():8}] {e.indicador.nombre}: {servicios.fmt(e.valor_actual)} ({cambio})")
            self.stdout.write(f"           {e.razon}")
