"""Cronopios: link a client's Instagram / Facebook to automatic publishing.

    python manage.py conectar_meta --espacio "Cliente" --red instagram
    python manage.py conectar_meta --espacio "Cliente" --red facebook --crear-canal
    python manage.py conectar_meta --espacio "Cliente" --red instagram --cuenta ID
    python manage.py conectar_meta --espacio "Cliente" --red instagram --auto-publicar si|no

The real account (the one with the token) is connected first through BrightBean's
normal Meta login (Settings > connect account). This command only shows the
accounts it can use, links the chosen one to the client's validation channel, and
reports the state. It never turns the switch on by itself: only an explicit
``--auto-publicar si`` does, and only when everything is ready.
"""

import uuid

from django.core.management.base import BaseCommand, CommandError

from apps.client_portal.meta import CUENTAS_REALES, NOMBRE_RED, REDES
from apps.client_portal.models import ConexionMeta
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


class Command(BaseCommand):
    help = (
        "Enlaza la cuenta real de Instagram o Facebook de un cliente con la publicación automática y muestra el estado."
    )

    def add_arguments(self, parser):
        parser.add_argument("--espacio", required=True, help="Nombre o id del espacio de trabajo del cliente.")
        parser.add_argument("--red", required=True, choices=REDES)
        parser.add_argument("--cuenta", default="", help="Id de la cuenta real conectada (si hay más de una).")
        parser.add_argument(
            "--crear-canal", action="store_true", help="Crea el canal de validación de esta red si no existe."
        )
        parser.add_argument(
            "--auto-publicar", choices=["si", "no"], default="", help="Prende o apaga la publicación automática."
        )

    def handle(self, *args, **opts):
        red = opts["red"]
        ws = self._espacio(opts["espacio"])
        conexion, _ = ConexionMeta.objects.get_or_create(workspace=ws, red=red)

        if opts["crear_canal"]:
            _, creado = SocialAccount.objects.get_or_create(
                workspace=ws,
                platform=red,
                account_platform_id=SocialAccount.VALIDATION_PLACEHOLDER_PREFIX + red,
                defaults={"account_name": f"{NOMBRE_RED[red]} (validación)", "connection_status": "connected"},
            )
            if creado:
                self.stdout.write(f"Canal de validación de {NOMBRE_RED[red]} creado.")

        candidatas = list(
            SocialAccount.objects.filter(workspace=ws, platform__in=CUENTAS_REALES[red]).exclude(
                account_platform_id__startswith=SocialAccount.VALIDATION_PLACEHOLDER_PREFIX
            )
        )
        if opts["cuenta"]:
            elegida = next((c for c in candidatas if str(c.id) == opts["cuenta"]), None)
            if elegida is None:
                raise CommandError("Esa cuenta no es una cuenta real de esta red en este espacio.")
            self._enlazar(conexion, elegida)
        elif conexion.cuenta_real_id is None and len(candidatas) == 1:
            self._enlazar(conexion, candidatas[0])
        elif conexion.cuenta_real_id is None and len(candidatas) > 1:
            self.stdout.write("Hay varias cuentas posibles; elige una con --cuenta ID:")
            for c in candidatas:
                self.stdout.write(f"  {c.id}  {c.account_name} ({c.get_platform_display()})")

        conexion.refresh_from_db()
        if opts["auto_publicar"]:
            if opts["auto_publicar"] == "si":
                if not conexion.lista:
                    raise CommandError("No se prende: la cuenta real no está enlazada o su conexión no está activa.")
                if not SocialAccount.objects.filter(
                    workspace=ws,
                    platform=red,
                    account_platform_id__startswith=SocialAccount.VALIDATION_PLACEHOLDER_PREFIX,
                ).exists():
                    raise CommandError(
                        f"No se prende: este cliente no tiene canal de validación de {NOMBRE_RED[red]} (usa --crear-canal)."
                    )
            conexion.auto_publicar = opts["auto_publicar"] == "si"
            conexion.save(update_fields=["auto_publicar", "updated_at"])
        self._resumen(ws, red, conexion, candidatas)

    def _enlazar(self, conexion, cuenta):
        conexion.cuenta_real = cuenta
        conexion.save(update_fields=["cuenta_real", "updated_at"])
        self.stdout.write(f"Cuenta enlazada: {cuenta.account_name} ({cuenta.get_platform_display()}).")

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

    def _resumen(self, ws, red, conexion, candidatas):
        cuenta = conexion.cuenta_real
        self.stdout.write("")
        self.stdout.write(f"Espacio: {ws.name} ({ws.id}) · {NOMBRE_RED[red]}")
        if cuenta is None:
            self.stdout.write(
                "  Cuenta real: sin enlazar. Conéctala en el panel (Ajustes > conectar cuenta) y vuelve a correr esto."
            )
        else:
            vence = cuenta.token_expires_at.strftime("%d/%m/%Y") if cuenta.token_expires_at else "sin fecha"
            self.stdout.write(
                f"  Cuenta real: {cuenta.account_name} · estado {cuenta.connection_status} · token vence {vence}"
            )
            self.stdout.write(f"  Lista para publicar: {'sí' if conexion.lista else 'NO (reconectar)'}")
        canal = SocialAccount.objects.filter(
            workspace=ws, platform=red, account_platform_id__startswith=SocialAccount.VALIDATION_PLACEHOLDER_PREFIX
        ).exists()
        self.stdout.write(f"  Canal de validación: {'existe' if canal else 'no existe (--crear-canal)'}")
        self.stdout.write(
            f"  Publicación automática: {'PRENDIDA' if conexion.auto_publicar else 'apagada (las piezas salen en el aviso de las 8:00)'}"
        )
