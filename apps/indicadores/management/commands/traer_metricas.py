"""Cronopios: trae las métricas diarias de GA4 y Search Console (vía Composio).

    python manage.py traer_metricas [--espacio X] [--relleno] [--dias N] [--dry-run] [--max-llamadas N]

Corre una vez al día (timer cronopios-metricas). Solo LEE. Por cada cliente con la
conexión ACTIVA vuelve a leer los últimos días (los datos se completan después) y
reemplaza sus valores: es idempotente. Search Console se lee hasta ``hoy - rezago``
(3 días) para no guardar días incompletos. Con ``--relleno`` trae hasta 90 días hacia
atrás, por tramos de 30 días, respetando un tope de llamadas; si se corta, la próxima
corrida sigue donde quedó.

Lo que trae se guarda en ``MetricaDiaria`` y se copia a los valores diarios de los
indicadores configurados (los mismos que carga ``cargar_indicador``): el semáforo
no cambia. Si la API falla no se escribe nada y el semáforo queda gris, nunca rojo.
"""

import logging

from django.core.mail import EmailMessage
from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.indicadores.conector import GA4, GSC, LectorComposio, Medido, rango_a_traer, traer_fuente
from apps.indicadores.models import ConexionMetricas
from apps.indicadores.servicios import hoy_del_cliente
from apps.members.models import OrgMembership

logger = logging.getLogger(__name__)
NOMBRE = {GA4: "Google Analytics", GSC: "Search Console"}


class Command(BaseCommand):
    help = "Trae las métricas diarias de GA4 y Search Console de cada cliente activo."

    def add_arguments(self, p):
        p.add_argument("--espacio", default="", help="Solo este cliente (nombre o id).")
        p.add_argument("--relleno", action="store_true", help="Trae hasta 90 días hacia atrás, por tramos.")
        p.add_argument(
            "--dias",
            type=int,
            help="Cuántos días leer (por defecto, los de «releer_dias»; con --relleno, los del relleno).",
        )
        p.add_argument(
            "--dry-run", action="store_true", help="Muestra qué leería, sin llamar a Composio ni guardar nada."
        )
        p.add_argument("--max-llamadas", type=int, help="Tope de llamadas a Composio en esta corrida.")

    def handle(self, *args, **o):
        qs = ConexionMetricas.objects.filter(activo=True).select_related("workspace", "workspace__organization")
        if o["espacio"]:
            from apps.indicadores.util import resolver_espacio

            qs = qs.filter(workspace=resolver_espacio(o["espacio"]))
        conexiones = list(qs.order_by("workspace__name"))
        if not conexiones:
            self.stdout.write("No hay clientes con la lectura de métricas activa.")
            return

        dry = o["dry_run"]
        medido = None if dry else Medido(LectorComposio(), o["max_llamadas"])
        for con in conexiones:
            ws = con.workspace
            hoy = hoy_del_cliente(ws)
            for fuente, lista in ((GA4, con.ga4_lista), (GSC, con.gsc_lista)):
                if not lista:
                    continue
                if dry:
                    tramos = rango_a_traer(con, fuente, hoy, relleno=o["relleno"], dias=o["dias"])
                    plan = ", ".join(f"{d:%d/%m}–{h:%d/%m}" for d, h in tramos) or "nada pendiente"
                    self.stdout.write(f"[dry-run] {ws.name} · {NOMBRE[fuente]}: {plan}")
                    continue
                res = traer_fuente(medido, con, fuente, hoy, relleno=o["relleno"], dias=o["dias"])
                self._registrar(con, fuente, res)
                self._informar(ws, fuente, res)
                if res.tipo_error == "cuota":
                    self.stdout.write(self.style.WARNING("Cuota agotada: se corta la corrida; mañana se sigue."))
                    return
                if res.incompleto:
                    self.stdout.write(
                        self.style.WARNING(f"Tope de {medido.limite} llamadas: se sigue en la próxima corrida.")
                    )
                    return
        if not dry:
            self.stdout.write(f"Listo. Llamadas a Composio: {medido.llamadas}.")

    def _informar(self, ws, fuente, res):
        for aviso in dict.fromkeys(res.avisos):
            self.stdout.write(self.style.WARNING(f"{ws.name} · {NOMBRE[fuente]}: AVISO: {aviso}"))
        if res.error:
            self.stdout.write(self.style.ERROR(f"{ws.name} · {NOMBRE[fuente]}: ERROR ({res.tipo_error}): {res.error}"))
        else:
            g = res.guardado
            self.stdout.write(
                f"{ws.name} · {NOMBRE[fuente]}: {res.tramos} tramo(s), {g.nuevos} nuevos, {g.actualizados} reemplazados, "
                f"{g.nulos} sin dato, {res.copiados} valores al semáforo."
            )

    def _registrar(self, con, fuente, res):
        """Guarda el estado de la lectura y avisa por correo cuando aparece un error nuevo."""
        prefijo = "ga4" if fuente == GA4 else "gsc"
        anterior = getattr(con, f"{prefijo}_error")
        if res.error:
            setattr(con, f"{prefijo}_error", res.error[:2000])
            con.save(update_fields=[f"{prefijo}_error"])
            if res.error[:2000] != anterior:  # un correo por problema nuevo, no uno por día
                self._correo(con, fuente, res)
        elif not res.incompleto:
            setattr(con, f"{prefijo}_ultima_lectura", timezone.now())
            setattr(con, f"{prefijo}_error", "")
            con.save(update_fields=[f"{prefijo}_ultima_lectura", f"{prefijo}_error"])
        if fuente == GA4:
            self._registrar_aviso(con, res)

    def _registrar_aviso(self, con, res):
        """El aviso de las conversiones: se muestra y llega un correo por aviso nuevo; se borra al recuperarse."""
        texto = " ".join(dict.fromkeys(res.avisos))[:2000]
        anterior = con.ga4_aviso
        if texto:
            con.ga4_aviso = texto
            con.save(update_fields=["ga4_aviso"])
            if texto != anterior:
                self._correo_aviso(con, texto)
        elif anterior and not res.incompleto and not res.error:
            con.ga4_aviso = ""
            con.save(update_fields=["ga4_aviso"])

    def _correo_aviso(self, con, texto):
        ws = con.workspace
        dueños = list(
            OrgMembership.objects.filter(organization=ws.organization, org_role="owner").values_list(
                "user__email", flat=True
            )
        )
        if not dueños:
            return
        try:
            EmailMessage(
                subject=f"Conversiones sin dato en Google Analytics: {ws.name}",
                body=(
                    f"Google Analytics se leyó bien, pero las conversiones (keyEvents) de {ws.name} no.\n\n{texto}\n\n"
                    "Sesiones, usuarios, canales y eventos se guardaron. Las conversiones quedan «sin dato» (gris en el "
                    "semáforo, nunca rojo y nunca 0). Se vuelven a leer solas en la próxima corrida; para rehacer días "
                    'anteriores: traer_metricas --espacio "..." --dias 90.'
                ),
                to=dueños,
            ).send()
        except Exception:
            logger.exception("No se pudo enviar el aviso de conversiones")

    def _correo(self, con, fuente, res):
        ws = con.workspace
        dueños = list(
            OrgMembership.objects.filter(organization=ws.organization, org_role="owner").values_list(
                "user__email", flat=True
            )
        )
        if not dueños:
            return
        consejo = {
            "cuota": "Es un límite de uso de Google: se reintenta solo en la próxima corrida.",
            "permiso": "Hay que volver a conectar la cuenta de Google (o darle acceso a la propiedad). Corre configurar_metricas --enlace.",
        }.get(res.tipo_error, "Si se repite mañana, revisa la configuración con configurar_metricas --verificar.")
        try:
            EmailMessage(
                subject=f"No se pudieron traer las métricas de {NOMBRE[fuente]}: {ws.name}",
                body=(
                    f"La lectura de {NOMBRE[fuente]} de {ws.name} falló.\n\nMotivo: {res.error}\n\n{consejo}\n\n"
                    "No se guardó ningún dato nuevo y el semáforo no se pinta de rojo por esto: sigue con lo que ya tenía "
                    "(o queda en gris si no hay datos)."
                ),
                to=dueños,
            ).send()
        except Exception:
            logger.exception("No se pudo enviar el aviso de falla de métricas")
