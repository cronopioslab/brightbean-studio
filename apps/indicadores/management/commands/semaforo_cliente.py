"""Cronopios: decide si el cliente ve el semáforo completo en su portal.

    python manage.py semaforo_cliente --espacio "Cliente" [--mostrar si|no]

Sin --mostrar solo informa. Por defecto está apagado: el cliente ve tendencias en
lenguaje positivo y neutro, sin colores ni razones internas.
"""

from django.core.management.base import BaseCommand

from apps.indicadores.models import ConfigSemaforo
from apps.indicadores.util import resolver_espacio


class Command(BaseCommand):
    help = "Muestra o cambia si el cliente ve el semáforo completo."

    def add_arguments(self, p):
        p.add_argument("--espacio", required=True)
        p.add_argument("--mostrar", choices=["si", "no"])

    def handle(self, *args, **o):
        ws = resolver_espacio(o["espacio"])
        config, _ = ConfigSemaforo.objects.get_or_create(workspace=ws)
        if o["mostrar"]:
            config.semaforo_completo_al_cliente = o["mostrar"] == "si"
            config.save()
        self.stdout.write(
            f"{ws.name}: el cliente {'VE el semáforo completo' if config.semaforo_completo_al_cliente else 've solo tendencias (semáforo completo apagado)'}."
        )
