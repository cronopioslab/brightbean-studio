"""Cronopios: carga valores diarios de un indicador (Search Console, GA4 o a mano).

    python manage.py cargar_indicador --espacio "Cliente" --nombre "Clics" --fecha 2026-11-20 --valor 134
    python manage.py cargar_indicador --espacio "Cliente" --nombre "Clics" --archivo clics.csv

Formato del CSV: UTF-8, separador coma, EXACTAMENTE dos columnas por línea: fecha
(AAAA-MM-DD) y valor (número con PUNTO decimal, sin separador de miles). La primera línea
puede ser un encabezado (por ejemplo «fecha,valor»). Se ignoran las líneas en blanco.
Cualquier otra línea (tres columnas, coma decimal, valor vacío) detiene la carga con el
número de línea, sin cargar nada. Volver a cargar una fecha la reemplaza. Los indicadores de la fuente
«red» leen las métricas de la cuenta conectada y no se cargan a mano.
"""

import csv
import datetime as dt
import math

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
                with open(o["archivo"], newline="", encoding="utf-8-sig") as f:
                    for n, fila in enumerate(csv.reader(f), 1):
                        if not fila or not "".join(fila).strip():
                            continue
                        if len(fila) != 2:
                            raise CommandError(
                                f"Línea {n}: se esperan 2 columnas (fecha,valor) y hay {len(fila)}. "
                                "Los decimales van con punto (12.5), no con coma."
                            )
                        try:
                            fecha = dt.date.fromisoformat(fila[0].strip())
                            valor = float(fila[1].strip())
                        except ValueError:
                            if n == 1:
                                continue  # encabezado
                            raise CommandError(f"Línea {n}: «{','.join(fila)}» no es «AAAA-MM-DD,valor».") from None
                        if not math.isfinite(valor):
                            raise CommandError(f"Línea {n}: el valor no es un número.")
                        filas.append((fecha, valor))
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
