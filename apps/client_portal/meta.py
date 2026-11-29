"""Cronopios: automatic Instagram / Facebook publishing for client-approved pieces.

The publishing itself is NOT reimplemented: BrightBean already ships complete
Facebook and Instagram providers (containers, carousels, multi-photo, status
polling, cleanup). ``PublicadorMeta`` is a thin adapter over them, so the rest of
the code (and the tests) never touch the Graph API. What is new here is only the
safety gate around them: the client-approval rule, the per-client switch, the
single "publishing" mark and the no-retry policy, shared with LinkedIn through
``apps.client_portal.linkedin``.

First version, on purpose: Instagram images and carousels of images, Facebook
text / link / photos. Reels, stories and video fall back to the manual flow.
"""

import logging
import re
from dataclasses import dataclass

from django.conf import settings

from apps.client_portal.linkedin import medios_de_pieza
from apps.social_accounts.models import SocialAccount

logger = logging.getLogger(__name__)

REDES = ("instagram", "facebook")
NOMBRE_RED = {"instagram": "Instagram", "facebook": "Facebook"}
# Which real (token-holding) accounts may back each network's validation channel.
CUENTAS_REALES = {"instagram": ("instagram", "instagram_login"), "facebook": ("facebook",)}

MB = 1024 * 1024
IG_MAX_TEXTO = 2200
IG_MAX_HASHTAGS = 30
IG_MAX_MENCIONES = 20
IG_MAX_BYTES = 8 * MB
IG_RATIO_MIN, IG_RATIO_MAX = 4 / 5, 1.91
IG_MAX_CARRUSEL = 10  # Meta now documents 20; BrightBean's provider is written for 10
FB_MAX_TEXTO = 63206
FB_MAX_BYTES = 4 * MB
FB_MAX_FOTOS = 10  # providers.facebook.FACEBOOK_MAX_ATTACHED_MEDIA
TIPOS_MANUALES = {"reel", "story", "video", "short"}
EXT_MIME = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png"}


def es_canal_meta_de_validacion(account) -> bool:
    return account.platform in REDES and account.is_validation_placeholder


def _mime(asset) -> str:
    if asset.mime_type in ("image/jpeg", "image/png"):
        return asset.mime_type
    return EXT_MIME.get(asset.file_extension, "")


def _problema_de_imagen(asset, red) -> str:
    """Why one image cannot be sent as-is to ``red`` ("" = fine)."""
    mime = _mime(asset)
    nombre = f"«{asset.filename}»"
    if red == "instagram":
        if mime != "image/jpeg":
            return f"{nombre} no es JPEG (Instagram solo acepta JPEG por la API)"
        if asset.file_size and asset.file_size > IG_MAX_BYTES:
            return f"{nombre} pesa más de 8 MB, el máximo de Instagram"
        if not (asset.width and asset.height):
            return f"no se pudo comprobar la proporción de {nombre}"
        ratio = asset.width / asset.height
        if not (IG_RATIO_MIN <= ratio <= IG_RATIO_MAX):
            return f"la proporción de {nombre} no está entre 4:5 y 1,91:1"
    else:
        if not mime:
            return f"{nombre} no es JPG ni PNG"
        if asset.file_size and asset.file_size > FB_MAX_BYTES:
            return f"{nombre} pesa más de 4 MB, el máximo de Facebook"
    return ""


def motivo_manual_meta(pp, conexion) -> str:
    """Why this piece cannot be published automatically ("" = it can)."""
    red = pp.social_account.platform
    nombre = NOMBRE_RED.get(red, red)
    if conexion is None or conexion.cuenta_real_id is None:
        return f"la cuenta real de {nombre} todavía no está conectada"
    if not conexion.lista:
        return f"la conexión de {nombre} venció o se cayó y hay que reconectarla"
    if hasattr(pp, "publicacion_meta"):
        return "ya hubo un intento automático con esta pieza (se revisa a mano para no duplicar)"
    if pp.platform_specific_media:
        return "la pieza tiene archivos propios para este canal, que la publicación automática no maneja"
    pista = (pp.platform_extra or {}).get("post_type")
    if pista in TIPOS_MANUALES:
        return "los reels, historias y videos todavía no se publican solos"

    texto = (pp.effective_caption or "").strip()
    medios = medios_de_pieza(pp)
    if not texto and not medios:
        return "la pieza no tiene texto ni imágenes"
    for asset in medios:
        if asset.media_type == "video":
            return "los videos todavía no se publican solos"
        if asset.media_type != "image":
            return f"el archivo «{asset.filename}» no es una imagen que se pueda publicar sola"

    if red == "instagram":
        if not medios:
            return "Instagram necesita al menos una imagen"
        if len(texto) > IG_MAX_TEXTO:
            return f"el texto tiene {len(texto)} caracteres e Instagram admite {IG_MAX_TEXTO}"
        if len(re.findall(r"(?<!\w)#\w+", texto)) > IG_MAX_HASHTAGS:
            return f"el texto tiene más de {IG_MAX_HASHTAGS} hashtags, el máximo de Instagram"
        if len(re.findall(r"(?<!\w)@\w+", texto)) > IG_MAX_MENCIONES:
            return f"el texto tiene más de {IG_MAX_MENCIONES} menciones, el máximo de Instagram"
        if len(medios) > IG_MAX_CARRUSEL:
            return f"el carrusel tiene {len(medios)} imágenes y se publican solas hasta {IG_MAX_CARRUSEL}"
    else:
        if len(texto) > FB_MAX_TEXTO:
            return f"el texto tiene {len(texto)} caracteres y Facebook admite {FB_MAX_TEXTO}"
        if len(medios) > FB_MAX_FOTOS:
            return f"tiene {len(medios)} fotos y se publican solas hasta {FB_MAX_FOTOS}"
    for asset in medios:
        problema = _problema_de_imagen(asset, red)
        if problema:
            return problema
    return ""


# ---------------------------------------------------------------------------
# Adapter over BrightBean's own providers
# ---------------------------------------------------------------------------


class MetaError(Exception):
    """Meta clearly refused the request: nothing was published."""


class ResultadoInciertoMetaError(MetaError):
    """The request may have reached Meta: the post may or may not exist."""


@dataclass
class PublicadoMeta:
    post_id: str
    url: str


def tipo_de_publicacion(red: str, n_medios: int):
    from providers.types import PostType

    if red == "instagram":
        return PostType.CAROUSEL if n_medios > 1 else PostType.IMAGE
    return PostType.IMAGE if n_medios else PostType.TEXT


def _es_rechazo_claro(exc) -> bool:
    """A refusal by the platform before anything was written (safe to call a failure)."""
    from providers.exceptions import APIError, RateLimitError

    if isinstance(exc, RateLimitError):
        return True
    if getattr(exc, "retryable", True) is False:
        return True
    status = getattr(exc, "status_code", None)
    return isinstance(exc, APIError) and status is not None and 400 <= status < 500


class PublicadorMeta:
    """Publishes ONE piece through the existing provider for ``cuenta`` (the real,
    connected account). Never retried here or by callers."""

    def publicar(
        self, *, cuenta: SocialAccount, pieza_id, texto: str, urls: list[str], tipos: list[str]
    ) -> PublicadoMeta:
        from providers.exceptions import ProviderError
        from providers.types import PublishContent

        red = "facebook" if cuenta.platform == "facebook" else "instagram"
        extra = {}
        if cuenta.platform == "facebook":
            extra["page_id"] = cuenta.account_platform_id
        elif cuenta.platform == "instagram":
            extra["ig_user_id"] = cuenta.account_platform_id
        try:
            # Same token resolution (and refresh) the publishing engine uses.
            from apps.publisher.engine import _provider_and_access_token

            provider, token = _provider_and_access_token(cuenta)
        except Exception as exc:
            raise MetaError(f"No se pudo preparar la conexión con {NOMBRE_RED[red]}: {exc}") from exc

        contenido = PublishContent(
            text=texto,
            media_urls=urls,
            media_types=tipos,
            post_type=tipo_de_publicacion(red, len(urls)),
            extra=extra,
            # Stable per piece (the engine uses the same shape); Meta ignores it,
            # but a provider that honours it would also be protected.
            idempotency_key=f"brightbean-{pieza_id}",
        )
        try:
            resultado = provider.publish_post(token, contenido)
        except ProviderError as exc:
            if _es_rechazo_claro(exc):
                raise MetaError(str(exc)) from exc
            raise ResultadoInciertoMetaError(str(exc)) from exc
        except Exception as exc:  # timeouts, dropped connections: outcome unknown
            raise ResultadoInciertoMetaError(f"La llamada a {NOMBRE_RED[red]} se cortó: {exc}") from exc
        if not resultado.platform_post_id:
            raise ResultadoInciertoMetaError(
                f"{NOMBRE_RED[red]} dijo que salió, pero la respuesta no trae el id de la publicación."
            )
        return PublicadoMeta(post_id=str(resultado.platform_post_id), url=resultado.url or "")


def tope_diario() -> int:
    """Soft daily cap per workspace and network (Instagram allows 50 per 24 h)."""
    return getattr(settings, "META_AUTO_MAX_POR_DIA", 25)
