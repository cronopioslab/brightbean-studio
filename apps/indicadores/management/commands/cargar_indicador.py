"""Cronopios: carga valores diarios de un indicador (Search Console, GA4 o a mano).

    python manage.py cargar_indicador --espacio "Cliente" --nombre "Clics" --fecha 2026-11-20 --valor 134
    python manage.py cargar_indicador --espacio "Cliente" --nombre "Clics" --archivo clics.csv

El CSV tiene dos columnas: fecha (AAAA-MM-DD) y valor; la primera línea puede ser
un encabezado. Volver a cargar una fecha la reemplaza. Los indicadores de la fuente
«red» leen las métricas de la cuenta conectada y no se cargan a mano.
"""

import csv
import datetime as dt

from django.core.management.base import BaseCommand, CommandError

from apps.indicadores.models import Indicador, PuntoIndicador
from apps.indicadores.util import resolver_espacio, resolver_indicador


class Command(BaseCommand):
    help = "Carga valores diarios de un indicador."

    def add_arguments(self, p):
        p.add_argument("--espacio", required=True)
        p.add_argument("--nombre", required=True)
        p.add_argument("--fecha")
        p.add_argument("--valor", type=float)
        p.add_argument("--archivo")

    def handle(self, *args, **o):
        ind = resolver_indicador(resolver_espacio(o["espacio"]), o["nombre"])
        if ind.fuente == Indicador.Fuente.RED:
            raise CommandError("Este indicador lee las métricas de la cuenta conectada: no se carga a mano.")
        filas = []
        if o["archivo"]:
            try:
                with open(o["archivo"], newline="", encoding="utf-8") as f:
                    for n, fila in enumerate(csv.reader(f), 1):
                        if not fila or not fila[0].strip():
                            continue
                        try:
                            filas.append((dt.date.fromisoformat(fila[0].strip()), float(fila[1].replace(",", "."))))
                        except (ValueError, IndexError):
                            if n == 1:
                                continue  # encabezado
                            raise CommandError(f"Línea {n} del archivo no es «AAAA-MM-DD,valor»: {fila}") from None
            except OSError as exc:
                raise CommandError(f"No se pudo leer el archivo: {exc}") from exc
        elif o["fecha"] and o["valor"] is not None:
            try:
                filas.append((dt.date.fromisoformat(o["fecha"]), o["valor"]))
            except ValueError:
                raise CommandError("La fecha debe ser AAAA-MM-DD.") from None
        else:
            raise CommandError("Indica --fecha y --valor, o --archivo.")
        for fecha, valor in filas:
            PuntoIndicador.objects.update_or_create(indicador=ind, fecha=fecha, defaults={"valor": valor})
        self.stdout.write(f"{len(filas)} valor(es) cargados en «{ind.nombre}».")
