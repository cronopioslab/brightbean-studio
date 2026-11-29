"""Cronopios: publish client-approved pieces to LinkedIn company pages (Composio).

    python manage.py publicar_linkedin [--dry-run] [--espacio X] [--incluir-apagados]

Run every 5 minutes by the cronopios-linkedin timer (see deploy/cronopios-update.sh).

Takes LinkedIn pieces that are approved BY THE CLIENT, whose publish time has
come, in workspaces whose ``auto_publicar_linkedin`` switch is ON (it is off by
default), publishes them as the client's company page and moves them to
``published``. Anything it cannot or should not publish stays ``approved`` and
keeps appearing in the 08:00 manual email (``aviso_publicar``), with a note.

Safety rules, in the order they are applied:
  * nothing is published unless the status is re-checked INSIDE a row lock and
    the last approval is the client's;
  * the piece is moved to ``publishing`` and a unique ``PublicacionLinkedIn``
    row is written and COMMITTED before Composio is called, so a second run (or
    a second worker) cannot pick it up again;
  * a failure ends in ``failed`` with the reason saved and an email, and is
    never retried automatically, because a retry could post twice.
"""

import logging
from zoneinfo import ZoneInfo

from django.core.mail import EmailMessage
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.client_portal.linkedin import (
    ComposioError,
    ComposioLinkedIn,
    ResultadoInciertoError,
    aprobada_por_cliente,
    es_canal_linkedin_de_validacion,
    medios_de_pieza,
    momento_publicacion,
    motivo_manual,
    sincronizar_post_padre,
    url_publica_medio,
    vencida,
)
from apps.client_portal.models import ConexionLinkedIn, PublicacionLinkedIn
from apps.composer.models import PlatformPost
from apps.members.models import OrgMembership
from apps.social_accounts.models import SocialAccount

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Publica en LinkedIn las piezas aprobadas por el cliente cuya hora ya llegó."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true", help="Muestra qué publicaría, sin llamar a Composio ni cambiar nada."
        )
        parser.add_argument("--espacio", default="", help="Solo este espacio de trabajo (nombre o id).")
        parser.add_argument(
            "--incluir-apagados",
            action="store_true",
            help="Solo con --dry-run: incluye espacios con el interruptor apagado, para ver qué pasaría si se prendiera.",
        )
        parser.add_argument("--max-piezas", type=int, default=10, help="Tope de piezas por corrida (por defecto 10).")

    # ------------------------------------------------------------------

    def handle(self, *args, **opts):
        dry = opts["dry_run"]
        if opts["incluir_apagados"] and not dry:
            raise CommandError("--incluir-apagados solo se puede usar junto con --dry-run.")

        ahora = timezone.now()
        qs = (
            PlatformPost.objects.filter(status="approved")
            .filter(social_account__platform="linkedin_company")
            .filter(social_account__account_platform_id__startswith=SocialAccount.VALIDATION_PLACEHOLDER_PREFIX)
            .exclude(social_account__account_handle__contains="@")
            .filter(post__workspace__conexion_linkedin__isnull=False)
            .annotate(cuando=Coalesce("scheduled_at", "post__scheduled_at", "post__proposed_publish_at"))
            .exclude(cuando__isnull=True)
            .filter(cuando__lte=ahora)
            .select_related("post", "post__workspace", "social_account")
            .order_by("cuando")
        )
        if not (dry and opts["incluir_apagados"]):
            qs = qs.filter(post__workspace__conexion_linkedin__auto_publicar_linkedin=True)
        if opts["espacio"]:
            qs = self._filtrar_espacio(qs, opts["espacio"])

        ids = [pp.id for pp in qs if vencida(pp, ahora)][: opts["max_piezas"]]
        if not ids:
            self.stdout.write("No hay piezas de LinkedIn para publicar.")
            return

        cliente = None if dry else ComposioLinkedIn()
        publicadas = fallidas = omitidas = 0
        for pp_id in ids:
            resultado = self._procesar(pp_id, dry=dry, cliente=cliente, incluir_apagados=opts["incluir_apagados"])
            if resultado == "publicada":
                publicadas += 1
            elif resultado == "fallida":
                fallidas += 1
            else:
                omitidas += 1
        self.stdout.write(
            f"{'[dry-run] ' if dry else ''}LinkedIn: {publicadas} publicada(s), {fallidas} fallida(s), {omitidas} omitida(s)."
        )

    def _filtrar_espacio(self, qs, texto):
        from apps.workspaces.models import Workspace

        try:
            import uuid

            filtro = {"id": uuid.UUID(texto)}
        except ValueError:
            filtro = {"name__iexact": texto}
        ids = list(Workspace.objects.filter(**filtro).values_list("id", flat=True))
        if not ids:
            raise CommandError(f"No encuentro el espacio «{texto}».")
        return qs.filter(post__workspace_id__in=ids)

    # ------------------------------------------------------------------

    def _procesar(self, pp_id, *, dry, cliente, incluir_apagados=False) -> str:
        if dry:
            return self._simular(pp_id, incluir_apagados)

        # 1. Claim: re-check everything inside a row lock, then commit the
        #    "publishing" mark BEFORE anything leaves for Composio.
        try:
            with transaction.atomic():
                pp = (
                    PlatformPost.objects.select_for_update(of=("self",))
                    .select_related("post", "post__workspace", "social_account")
                    .get(id=pp_id)
                )
                conexion = ConexionLinkedIn.objects.filter(workspace_id=pp.post.workspace_id).first()
                if not self._puede_publicarse(pp, conexion):
                    return "omitida"
                with transaction.atomic():  # savepoint: the unique row is the last guard
                    publicacion = PublicacionLinkedIn.objects.create(platform_post=pp)
                pp.transition_to("publishing")
                pp.save(update_fields=[*PlatformPost.TRANSITION_FIELDS, "updated_at"])
        except IntegrityError:
            logger.warning("LinkedIn: la pieza %s ya tenía un intento registrado; se omite.", pp_id)
            return "omitida"
        except PlatformPost.DoesNotExist:
            return "omitida"

        # 2. Publish. From here on a failure is final: no retries.
        texto = (pp.effective_caption or "").strip()
        urls = [url_publica_medio(a) for a in medios_de_pieza(pp)]
        try:
            publicado = cliente.publicar(
                user_id=conexion.composio_user_id,
                connected_account_id=conexion.composio_connected_account_id,
                autor_urn=conexion.organizacion_urn,
                texto=texto,
                imagenes_urls=urls,
            )
        except ResultadoInciertoError as exc:
            self._fallar(pp, publicacion, str(exc), incierto=True)
            return "fallida"
        except ComposioError as exc:
            self._fallar(pp, publicacion, str(exc), incierto=False)
            return "fallida"
        except Exception as exc:  # anything unexpected: treat as unknown outcome
            logger.exception("LinkedIn: error inesperado con la pieza %s", pp.id)
            self._fallar(pp, publicacion, f"Error inesperado: {exc}", incierto=True)
            return "fallida"

        # 3. Record the outcome.
        try:
            with transaction.atomic():
                pp = PlatformPost.objects.select_for_update(of=("self",)).select_related("post").get(id=pp.id)
                pp.transition_to("published")
                pp.platform_post_id = publicado.urn
                pp.publish_error = ""
                pp.save(update_fields=[*PlatformPost.TRANSITION_FIELDS, "updated_at"])
                publicacion.estado = PublicacionLinkedIn.Estado.PUBLICADA
                publicacion.post_urn = publicado.urn
                publicacion.post_url = publicado.url
                publicacion.save()
                sincronizar_post_padre(pp.post)
        except Exception:
            # The post IS live but we could not record it. Say so loudly.
            logger.exception("LinkedIn: salió la pieza %s (%s) pero no se pudo registrar", pp.id, publicado.urn)
            self._correo(
                pp,
                "URGENTE: salió en LinkedIn pero no se pudo registrar",
                f"La pieza salió en LinkedIn ({publicado.url or publicado.urn}) pero no se pudo guardar en el panel.\n"
                "Revisa la pieza a mano: puede quedar marcada como fallida sin serlo. NO la publiques otra vez.",
            )
            return "fallida"

        self._correo(
            pp,
            f"Publicada en LinkedIn: {self._nombre(pp)}",
            f"Se publicó sola en la página de LinkedIn de {pp.post.workspace.name}.\n\n"
            f"Enlace: {publicado.url or publicado.urn}\n"
            f"Abrir en el panel: {self._enlace_panel(pp)}\n",
        )
        return "publicada"

    # ------------------------------------------------------------------

    def _puede_publicarse(self, pp, conexion) -> bool:
        """Every condition, checked again under the row lock."""
        if pp.status != "approved":
            return False
        if conexion is None or not conexion.auto_publicar_linkedin:
            return False
        if not es_canal_linkedin_de_validacion(pp.social_account) or "@" in (pp.social_account.account_handle or ""):
            return False
        if not vencida(pp):
            return False
        if not aprobada_por_cliente(pp):
            return False
        return not motivo_manual(pp, conexion)

    def _simular(self, pp_id, incluir_apagados) -> str:
        pp = (
            PlatformPost.objects.select_related("post", "post__workspace", "social_account")
            .filter(id=pp_id, status="approved")
            .first()
        )
        if pp is None:
            return "omitida"
        ws = pp.post.workspace
        conexion = ConexionLinkedIn.objects.filter(workspace=ws).first()
        tz = ZoneInfo(ws.effective_timezone or "UTC")
        cuando = momento_publicacion(pp).astimezone(tz)
        cabecera = f"{ws.name} · pieza {pp.post_id} · {cuando:%d/%m %H:%M} ({ws.effective_timezone})"
        if not aprobada_por_cliente(pp):
            self.stdout.write(f"[dry-run] NO publicaría (la última aprobación no es del cliente): {cabecera}")
            return "omitida"
        motivo = motivo_manual(pp, conexion)
        if motivo:
            self.stdout.write(f"[dry-run] iría a MANUAL: {cabecera}\n    motivo: {motivo}")
            return "omitida"
        apagado = "" if conexion.auto_publicar_linkedin else "  (interruptor APAGADO: hoy NO se publicaría)"
        self.stdout.write(f"[dry-run] publicaría: {cabecera}{apagado}")
        self.stdout.write(f"    como: {conexion.organizacion_urn}")
        self.stdout.write(f"    texto: {(pp.effective_caption or '').strip()[:200]}")
        for i, asset in enumerate(medios_de_pieza(pp), 1):
            self.stdout.write(f"    imagen {i}: {url_publica_medio(asset)}")
        return "omitida"

    def _fallar(self, pp, publicacion, motivo, *, incierto):
        try:
            with transaction.atomic():
                pp = (
                    PlatformPost.objects.select_for_update(of=("self",))
                    .select_related("post", "post__workspace")
                    .get(id=pp.id)
                )
                pp.transition_to("failed")
                pp.publish_error = motivo[:2000]
                pp.save(update_fields=[*PlatformPost.TRANSITION_FIELDS, "updated_at"])
                publicacion.estado = PublicacionLinkedIn.Estado.FALLIDA
                publicacion.error = motivo[:2000]
                publicacion.resultado_incierto = incierto
                publicacion.save()
        except Exception:
            logger.exception("LinkedIn: no se pudo marcar como fallida la pieza %s", pp.id)
        aviso = (
            "OJO: no se sabe si LinkedIn alcanzó a crear la publicación. Revisa la página de LinkedIn ANTES de publicar a mano."
            if incierto
            else "Antes de publicar a mano, revisa igual la página de LinkedIn por si alcanzó a salir."
        )
        self._correo(
            pp,
            f"No se pudo publicar en LinkedIn: {self._nombre(pp)}",
            f"La pieza quedó como fallida en {pp.post.workspace.name}. No se reintenta sola para no duplicarla.\n\n"
            f"Motivo: {motivo}\n\n{aviso}\n\nAbrir en el panel: {self._enlace_panel(pp)}\n",
        )

    # -- email helpers -----------------------------------------------------

    def _nombre(self, pp):
        return (pp.post.title or pp.post.caption_snippet or str(pp.post_id))[:80]

    def _enlace_panel(self, pp):
        from django.conf import settings

        ws = pp.post.workspace
        return f"{getattr(settings, 'APP_URL', '').rstrip('/')}/workspace/{ws.id}/compose/{pp.post_id}/"

    def _correo(self, pp, asunto, cuerpo):
        org = pp.post.workspace.organization
        dueños = list(
            OrgMembership.objects.filter(organization=org, org_role="owner").values_list("user__email", flat=True)
        )
        if not dueños:
            logger.warning("LinkedIn: no hay dueños a quienes avisar (%s)", asunto)
            return
        try:
            EmailMessage(subject=asunto, body=cuerpo, to=dueños).send()
        except Exception:
            logger.exception("LinkedIn: no se pudo enviar el correo «%s»", asunto)
