"""Cronopios: automatic LinkedIn company-page publishing through Composio.

Everything that talks to Composio lives in ``ComposioLinkedIn`` (the adapter) so
the SDK, which Composio itself calls "legacy" for direct execution, can be
swapped in one place. Everything else here is plain Django and is what the
tests exercise with the adapter replaced by a fake.

Nothing in this module may publish a piece the client has not approved: see
``aprobada_por_cliente``.
"""

import logging
import re
from dataclasses import dataclass, field

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from apps.approvals.models import ApprovalAction
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount

logger = logging.getLogger(__name__)

TOOL_PUBLICAR = "LINKEDIN_CREATE_LINKED_IN_POST"
TOOLKIT = "linkedin"
MAX_TEXTO = 3000  # LinkedIn / Composio limit for ``commentary``
MAX_IMAGENES = 20
MIMES_IMAGEN = {"image/jpeg", "image/png", "image/gif"}
EXTENSIONES_IMAGEN = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif"}
URN_ORGANIZACION = re.compile(r"^urn:li:organization:\d+$")


# ---------------------------------------------------------------------------
# Rules: who may be published, when, and what Composio cannot do
# ---------------------------------------------------------------------------


def aprobada_por_cliente(pp) -> bool:
    """True only if the LAST approval-trail entry for this piece is an approval
    made by a user whose role in the workspace is ``client``.

    ``status == approved`` alone is not proof: the team can approve on the
    client's behalf, and a hold lifted by the team also lands on ``approved``.
    Anything newer than the client's approval (re-submission, changes, hold)
    makes this False, so the piece falls back to the manual flow.
    """
    last = (
        ApprovalAction.objects.filter(post_id=pp.post_id)
        .filter(Q(platform_post_id=pp.id) | Q(platform_post__isnull=True))
        .order_by("-created_at")
        .first()
    )
    if last is None or last.action != ApprovalAction.ActionType.APPROVED or last.user_id is None:
        return False
    return WorkspaceMembership.objects.filter(
        user_id=last.user_id,
        workspace_id=pp.post.workspace_id,
        workspace_role=WorkspaceMembership.WorkspaceRole.CLIENT,
    ).exists()


def momento_publicacion(pp):
    """The piece's publish time: its own, else the post's, else the proposed one
    (the same order the 08:00 email uses)."""
    post = pp.post
    return pp.scheduled_at or post.scheduled_at or post.proposed_publish_at


def vencida(pp, ahora=None, max_horas=None) -> bool:
    """Due, but not so stale that publishing now would surprise the client."""
    ahora = ahora or timezone.now()
    cuando = momento_publicacion(pp)
    if cuando is None or cuando > ahora:
        return False
    max_atraso = max_horas if max_horas is not None else getattr(settings, "LINKEDIN_AUTO_MAX_ATRASO_HORAS", 24)
    return (ahora - cuando).total_seconds() <= max_atraso * 3600


def es_canal_linkedin_de_validacion(account) -> bool:
    return account.platform == "linkedin_company" and account.is_validation_placeholder


def medios_de_pieza(pp):
    return [
        pm.media_asset
        for pm in pp.post.media_attachments.select_related("media_asset").order_by("position")
        if pm.media_asset.file
    ]


def _mimetype(asset) -> str:
    if asset.mime_type in MIMES_IMAGEN:
        return asset.mime_type
    return EXTENSIONES_IMAGEN.get(asset.file_extension, "")


def motivo_manual(pp, conexion) -> str:
    """Why this piece cannot be published automatically ("" = it can).

    Whatever returns a reason goes to the manual flow and shows up in the 08:00
    email with this reason as a note.
    """
    if conexion is None or not conexion.lista:
        return "la página de LinkedIn todavía no está conectada"
    if not URN_ORGANIZACION.match(conexion.organizacion_urn):
        return "el identificador de la página de LinkedIn no es válido (debe ser urn:li:organization:NÚMERO)"
    if hasattr(pp, "publicacion_linkedin"):
        return "ya hubo un intento automático con esta pieza (se revisa a mano para no duplicar)"
    if pp.platform_specific_media:
        return "la pieza tiene archivos propios para este canal, que la publicación automática no maneja"

    texto = (pp.effective_caption or "").strip()
    if len(texto) > MAX_TEXTO:
        return f"el texto tiene {len(texto)} caracteres y LinkedIn admite {MAX_TEXTO}"

    medios = medios_de_pieza(pp)
    if not texto and not medios:
        return "la pieza no tiene texto ni imágenes"
    for asset in medios:
        if asset.media_type == "video":
            return "los videos no se publican solos en páginas de empresa"
        if asset.media_type == "document":
            return "los documentos (PDF o carrusel) no se pueden adjuntar con la publicación automática"
        if asset.media_type not in ("image", "gif") or not _mimetype(asset):
            return f"el archivo «{asset.filename}» no es una imagen JPG, PNG o GIF"
    if len(medios) > MAX_IMAGENES:
        return f"tiene {len(medios)} imágenes y LinkedIn admite {MAX_IMAGENES}"
    if len(medios) > 1 and any(a.media_type == "gif" or _mimetype(a) == "image/gif" for a in medios):
        return "un GIF solo se publica solo cuando es la única imagen"
    return ""


def url_publica_medio(asset) -> str:
    """Absolute, public URL of a media file.

    NOTE: /media/ is served WITHOUT a session, so anyone holding this URL can
    fetch the file. That is what lets Composio's SDK stage it. File names are
    random enough not to be guessable, but they are not secret.
    """
    url = asset.file.url
    if url.startswith(("http://", "https://")):
        return url
    return f"{settings.APP_URL.rstrip('/')}{url}"


def url_de_post(urn: str) -> str:
    return f"https://www.linkedin.com/feed/update/{urn}/" if urn else ""


def sincronizar_post_padre(post) -> None:
    """Mirror the engine: keep Post.published_at in step with its children."""
    latest = max((p.published_at for p in post.platform_posts.all() if p.published_at), default=None)
    if latest and post.published_at != latest:
        post.published_at = latest
        post.save(update_fields=["published_at", "updated_at"])


# ---------------------------------------------------------------------------
# Composio adapter
# ---------------------------------------------------------------------------


class ComposioError(Exception):
    """The attempt failed and, as far as we can tell, nothing was posted."""


class ResultadoInciertoError(ComposioError):
    """The request may have reached LinkedIn: the post may or may not exist."""


@dataclass
class Publicado:
    urn: str
    url: str
    crudo: dict = field(default_factory=dict)


@dataclass
class EstadoConexion:
    id: str = ""
    estado: str = "SIN_CONEXION"  # ACTIVE, INITIATED, EXPIRED, FAILED, INACTIVE, SIN_CONEXION

    @property
    def activa(self) -> bool:
        return self.estado == "ACTIVE"


def preparar_imagenes(urls: list[str]) -> list:
    """Turn public URLs into the value Composio's ``images`` argument wants.

    The tool's real schema says each item is ``{name, mimetype, s3key}``
    (``file_uploadable``). With the SDK's automatic upload enabled it stages a
    URL into such a descriptor itself. Whether it does so for this tool's
    ``images`` array is the one thing the docs do not confirm, so it is isolated
    here: if the first real test shows a different shape is needed, this is the
    only function to change.
    """
    return list(urls)


class ComposioLinkedIn:
    """Thin wrapper over the Composio Python SDK. Imports it lazily so the rest
    of the app (and the test suite) never needs the package or the key."""

    def __init__(self, api_key: str | None = None):
        self.api_key = api_key if api_key is not None else getattr(settings, "COMPOSIO_API_KEY", "")

    def _cliente(self, *, subir_archivos: bool = False):
        if not self.api_key:
            raise ComposioError("Falta COMPOSIO_API_KEY en el .env del servidor.")
        try:
            from composio import Composio
        except ImportError as exc:  # pragma: no cover - depends on the install
            raise ComposioError("El paquete «composio» no está instalado en el servidor.") from exc
        kwargs = {"api_key": self.api_key}
        if subir_archivos:
            kwargs["dangerously_allow_auto_upload_download_files"] = True
        return Composio(**kwargs)

    # -- connection --------------------------------------------------------

    def crear_enlace(self, user_id: str, callback_url: str = "") -> tuple[str, str]:
        """Authorisation link for the client (or the agency) to connect the page.
        Returns ``(redirect_url, connected_account_id)``."""
        auth_config_id = getattr(settings, "COMPOSIO_LINKEDIN_AUTH_CONFIG_ID", "")
        if not auth_config_id:
            raise ComposioError(
                "Falta COMPOSIO_LINKEDIN_AUTH_CONFIG_ID: hace falta una configuración de autenticación "
                "propia de LinkedIn con el permiso w_organization_social."
            )
        kwargs = {"user_id": user_id, "auth_config_id": auth_config_id}
        if callback_url:
            kwargs["callback_url"] = callback_url
        try:
            solicitud = self._cliente().connected_accounts.link(**kwargs)
        except ComposioError:
            raise
        except Exception as exc:
            raise ComposioError(f"Composio no pudo crear el enlace: {exc}") from exc
        return solicitud.redirect_url, solicitud.id

    def estado(self, user_id: str, connected_account_id: str = "") -> EstadoConexion:
        """State of the connection; falls back to the user's active LinkedIn
        account when the stored id is missing."""
        cliente = self._cliente()
        try:
            if connected_account_id:
                cuenta = cliente.connected_accounts.get(connected_account_id)
                return EstadoConexion(id=connected_account_id, estado=str(getattr(cuenta, "status", "") or "").upper())
            activas = cliente.connected_accounts.list(user_ids=[user_id], toolkit_slugs=[TOOLKIT], statuses=["ACTIVE"])
            items = list(getattr(activas, "items", []) or [])
            if items:
                return EstadoConexion(id=items[0].id, estado="ACTIVE")
        except Exception as exc:
            raise ComposioError(f"Composio no pudo consultar la conexión: {exc}") from exc
        return EstadoConexion()

    # -- publishing --------------------------------------------------------

    def publicar(
        self,
        *,
        user_id: str,
        connected_account_id: str,
        autor_urn: str,
        texto: str,
        imagenes_urls: list[str],
    ) -> Publicado:
        """Publish ONE post as the company page. Never retried here or by callers."""
        cliente = self._cliente(subir_archivos=bool(imagenes_urls))
        argumentos = {"author": autor_urn, "commentary": texto, "visibility": "PUBLIC", "lifecycleState": "PUBLISHED"}
        if imagenes_urls:
            argumentos["images"] = preparar_imagenes(imagenes_urls)
        try:
            resp = cliente.tools.execute(
                TOOL_PUBLICAR,
                arguments=argumentos,
                user_id=user_id,
                connected_account_id=connected_account_id,
                version=getattr(settings, "COMPOSIO_LINKEDIN_VERSION", None) or None,
            )
        except Exception as exc:
            # The request may have gone out before the failure (timeout, dropped
            # connection): we cannot know whether LinkedIn created the post.
            raise ResultadoInciertoError(f"La llamada a Composio se cortó: {exc}") from exc
        return interpretar_respuesta(resp)


def interpretar_respuesta(resp) -> Publicado:
    """Read Composio's ``{data, error, successful}`` envelope. Per the tool's
    output schema ``data.x_restli_id`` is the post URN (``data.id`` also)."""
    if not isinstance(resp, dict):
        raise ResultadoInciertoError("Composio devolvió una respuesta que no se pudo leer.")
    if not resp.get("successful"):
        raise ComposioError(str(resp.get("error") or "Composio rechazó la publicación sin dar motivo."))
    data = resp.get("data") or {}
    urn = ""
    if isinstance(data, dict):
        urn = str(data.get("x_restli_id") or data.get("id") or "")
    if not urn:
        # LinkedIn said "successful" but we cannot find the post: it most likely
        # exists, so this is NOT a plain failure.
        raise ResultadoInciertoError("Composio dijo que salió, pero la respuesta no trae el id de la publicación.")
    return Publicado(urn=urn, url=url_de_post(urn), crudo=data if isinstance(data, dict) else {})


def cuentas_de_validacion_linkedin():
    return SocialAccount.objects.filter(
        platform="linkedin_company",
        account_platform_id__startswith=SocialAccount.VALIDATION_PLACEHOLDER_PREFIX,
    )
