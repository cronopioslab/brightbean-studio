"""Cronopios: connect (and inspect) a client's LinkedIn page through Composio.

    python manage.py conectar_linkedin --espacio "Cliente"
    python manage.py conectar_linkedin --espacio "Cliente" --urn-pagina urn:li:organization:123456
    python manage.py conectar_linkedin --espacio "Cliente" --auto-publicar si|no

With no options it shows the state; if the page is not connected yet it also
creates the Composio authorisation link to send to the client (or open yourself).
Run it again after the link has been used to confirm the connection.

It never turns the automatic-publishing switch on by itself: that only happens
with an explicit ``--auto-publicar si``.
"""

import re
import uuid

from django.core.management.base import BaseCommand, CommandError

from apps.client_portal.linkedin import URN_ORGANIZACION, ComposioError, ComposioLinkedIn
from apps.client_portal.models import ConexionLinkedIn
from apps.workspaces.models import Workspace


class Command(BaseCommand):
    help = "Genera el enlace de Composio para conectar la página de LinkedIn de un cliente y muestra el estado."

    def add_arguments(self, parser):
        parser.add_argument("--espacio", required=True, help="Nombre o id del espacio de trabajo del cliente.")
        parser.add_argument(
            "--urn-pagina", default="", help="urn:li:organization:NÚMERO (o solo el número) de la página."
        )
        parser.add_argument(
            "--auto-publicar", choices=["si", "no"], default="", help="Prende o apaga la publicación automática."
        )
        parser.add_argument(
            "--callback", default="", help="Dirección a la que vuelve el navegador tras autorizar (opcional)."
        )

    def handle(self, *args, **opts):
        ws = self._espacio(opts["espacio"])
        conexion, _ = ConexionLinkedIn.objects.get_or_create(workspace=ws)
        if not conexion.composio_user_id:
            conexion.composio_user_id = f"cronopios-{ws.id}"
            conexion.save(update_fields=["composio_user_id", "updated_at"])

        if opts["urn_pagina"]:
            urn = opts["urn_pagina"].strip()
            if re.fullmatch(r"\d+", urn):
                urn = f"urn:li:organization:{urn}"
            if not URN_ORGANIZACION.match(urn):
                raise CommandError("La página debe ser urn:li:organization:NÚMERO (el número de la página de empresa).")
            conexion.organizacion_urn = urn
            conexion.save(update_fields=["organizacion_urn", "updated_at"])
            self.stdout.write(f"Página guardada: {urn}")

        cliente = ComposioLinkedIn()
        estado = None
        try:
            estado = cliente.estado(conexion.composio_user_id, conexion.composio_connected_account_id)
            if estado.activa and estado.id != conexion.composio_connected_account_id:
                conexion.composio_connected_account_id = estado.id
                conexion.save(update_fields=["composio_connected_account_id", "updated_at"])
            if not estado.activa and not opts["auto_publicar"]:
                enlace, cuenta_id = cliente.crear_enlace(conexion.composio_user_id, opts["callback"])
                conexion.composio_connected_account_id = cuenta_id
                conexion.save(update_fields=["composio_connected_account_id", "updated_at"])
                self.stdout.write("")
                self.stdout.write("Enlace para autorizar la página de LinkedIn (lo abre quien administra la página):")
                self.stdout.write(f"  {enlace}")
                self.stdout.write(
                    "Vence en unos minutos. Después de usarlo, corre este comando otra vez para confirmar."
                )
        except ComposioError as exc:
            self.stdout.write(self.style.WARNING(f"Composio: {exc}"))

        if opts["auto_publicar"]:
            if opts["auto_publicar"] == "si" and not (estado and estado.activa and conexion.lista):
                raise CommandError(
                    "No se prende la publicación automática: la conexión no está activa o falta la página (--urn-pagina)."
                )
            conexion.auto_publicar_linkedin = opts["auto_publicar"] == "si"
            conexion.save(update_fields=["auto_publicar_linkedin", "updated_at"])

        self._resumen(ws, conexion, estado)

    def _espacio(self, texto):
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

    def _resumen(self, ws, conexion, estado):
        self.stdout.write("")
        self.stdout.write(f"Espacio: {ws.name} ({ws.id})")
        self.stdout.write(f"  Conexión en Composio: {estado.estado if estado else 'no se pudo consultar'}")
        self.stdout.write(f"  Página: {conexion.organizacion_urn or 'sin definir (usa --urn-pagina)'}")
        self.stdout.write(
            f"  Publicación automática: {'PRENDIDA' if conexion.auto_publicar_linkedin else 'apagada (las piezas salen en el aviso de las 8:00)'}"
        )
