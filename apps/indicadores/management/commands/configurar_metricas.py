"""Cronopios: configura de dónde se traen las métricas de un cliente.

    python manage.py configurar_metricas --espacio "Cliente" \
        --ga4-propiedad 123456789 --gsc-sitio sc-domain:ejemplo.com \
        --eventos "generate_lead,purchase" --cuenta-ga4 ca_xxx --cuenta-gsc ca_yyy --activo si
    python manage.py configurar_metricas --espacio "Cliente" --enlace ga4      # enlace para autorizar GA4
    python manage.py configurar_metricas --espacio "Cliente" --verificar       # estado de las conexiones

Solo cambia lo que se indica. Empieza APAGADO: hasta que se pone --activo si,
``traer_metricas`` no toca a este cliente. Sin secretos: la clave de Composio está en el .env.
"""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from apps.indicadores.conector import LectorComposio, LectorError
from apps.indicadores.models import ConexionMetricas
from apps.indicadores.util import resolver_espacio


class Command(BaseCommand):
    help = "Configura la lectura de GA4 y Search Console de un cliente."

    def add_arguments(self, p):
        p.add_argument("--espacio", required=True)
        p.add_argument("--ga4-propiedad", help="ID numérico de la propiedad GA4.")
        p.add_argument("--gsc-sitio", help="sc-domain:ejemplo.com o la URL exacta con barra final.")
        p.add_argument("--eventos", help="Eventos de GA4 que cuentan como conversión, separados por coma.")
        p.add_argument("--cuenta-ga4", help="Id de la cuenta conectada en Composio para GA4 (ca_...).")
        p.add_argument("--cuenta-gsc", help="Id de la cuenta conectada en Composio para Search Console (ca_...).")
        p.add_argument("--max-paginas", type=int)
        p.add_argument("--releer-dias", type=int)
        p.add_argument("--rezago-gsc", type=int)
        p.add_argument("--activo", choices=["si", "no"])
        p.add_argument("--enlace", choices=["ga4", "gsc"], help="Genera el enlace de autorización de Composio.")
        p.add_argument("--verificar", action="store_true", help="Consulta en Composio el estado de las cuentas.")

    def handle(self, *args, **o):
        ws = resolver_espacio(o["espacio"])
        con, _ = ConexionMetricas.objects.get_or_create(workspace=ws)
        if not con.composio_user_id:
            con.composio_user_id = f"cronopios-{ws.id}"
        mapa = {
            "ga4_propiedad": o["ga4_propiedad"],
            "gsc_sitio": o["gsc_sitio"],
            "ga4_cuenta_id": o["cuenta_ga4"],
            "gsc_cuenta_id": o["cuenta_gsc"],
            "max_paginas": o["max_paginas"],
            "releer_dias": o["releer_dias"],
            "rezago_gsc": o["rezago_gsc"],
        }
        for campo, valor in mapa.items():
            if valor is not None:
                setattr(con, campo, valor)
        if o["eventos"] is not None:
            con.eventos_clave = [e.strip() for e in o["eventos"].split(",") if e.strip()]
        if o["activo"]:
            if o["activo"] == "si" and not (con.ga4_lista or con.gsc_lista):
                raise CommandError(
                    "No se activa: falta al menos una fuente completa (propiedad/sitio y la cuenta conectada)."
                )
            con.activo = o["activo"] == "si"
        try:
            con.full_clean(exclude=["workspace"], validate_unique=False)
        except ValidationError as exc:
            raise CommandError("; ".join(exc.messages)) from exc
        con.save()

        lector = LectorComposio()
        try:
            if o["enlace"]:
                clave = "COMPOSIO_GA4_AUTH_CONFIG_ID" if o["enlace"] == "ga4" else "COMPOSIO_GSC_AUTH_CONFIG_ID"
                enlace, cuenta = lector.crear_enlace(con.composio_user_id, getattr(settings, clave, ""))
                campo = "ga4_cuenta_id" if o["enlace"] == "ga4" else "gsc_cuenta_id"
                setattr(con, campo, cuenta)
                con.save(update_fields=[campo])
                self.stdout.write(
                    f"\nEnlace para autorizar {o['enlace'].upper()} (lo abre quien tiene acceso a la cuenta de Google):\n  {enlace}"
                )
                self.stdout.write("Después de usarlo, corre --verificar para confirmar la conexión.")
            if o["verificar"]:
                for nombre, cuenta in (("GA4", con.ga4_cuenta_id), ("Search Console", con.gsc_cuenta_id)):
                    estado = lector.estado_cuenta(cuenta) if cuenta else "sin cuenta"
                    self.stdout.write(f"  {nombre}: {estado}")
        except LectorError as exc:
            self.stdout.write(self.style.WARNING(f"Composio: {exc}"))
        self._resumen(ws, con)

    def _resumen(self, ws, con):
        self.stdout.write(f"\nMétricas de {ws.name}: {'ACTIVO' if con.activo else 'apagado (no se trae nada)'}")
        self.stdout.write(
            f"  GA4: {con.propiedad_ga4 or 'sin propiedad'} · cuenta {con.ga4_cuenta_id or 'sin conectar'}"
        )
        self.stdout.write(
            f"  Search Console: {con.gsc_sitio or 'sin sitio'} · cuenta {con.gsc_cuenta_id or 'sin conectar'}"
        )
        self.stdout.write(f"  Eventos que cuentan como conversión: {', '.join(con.eventos_clave) or 'ninguno'}")
