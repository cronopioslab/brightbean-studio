"""Client Portal models (F-1.4).

Models:
    MagicLinkToken - Time-limited token for passwordless client access.
"""

import secrets
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone


def _generate_magic_token():
    return secrets.token_urlsafe(48)


def _default_expiry():
    return timezone.now() + timedelta(days=30)


class MagicLinkToken(models.Model):
    """A magic link token for passwordless client portal access."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="magic_link_tokens",
    )
    workspace = models.ForeignKey(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        related_name="magic_link_tokens",
    )
    token = models.CharField(
        max_length=128,
        unique=True,
        db_index=True,
        default=_generate_magic_token,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(default=_default_expiry)
    last_used_at = models.DateTimeField(null=True, blank=True)
    is_consumed = models.BooleanField(default=False)

    class Meta:
        db_table = "client_portal_magic_link_token"
        indexes = [
            models.Index(fields=["user", "workspace"], name="idx_magic_user_ws"),
        ]

    def __str__(self):
        return f"MagicLink for {self.user} → {self.workspace}"

    @property
    def is_expired(self):
        return timezone.now() > self.expires_at

    @property
    def is_valid(self):
        return not self.is_expired


class ConexionLinkedIn(models.Model):
    """Cronopios: how one client workspace publishes to its LinkedIn company page
    through Composio. One row per workspace. Holds NO secrets (the Composio API
    key lives only in the server's environment as COMPOSIO_API_KEY).

    ``auto_publicar_linkedin`` is OFF by default: while it is off the piece keeps
    showing up in the 08:00 manual-publishing email exactly as before.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.OneToOneField(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        related_name="conexion_linkedin",
    )
    # Composio's identifier for who owns the connection (its "user_id"/entity id).
    composio_user_id = models.CharField(max_length=128, blank=True, default="")
    # "ca_..." id of the connected account that authorised the page.
    composio_connected_account_id = models.CharField(max_length=128, blank=True, default="")
    # "urn:li:organization:123456" — the company page the posts are published as.
    organizacion_urn = models.CharField(max_length=128, blank=True, default="")
    auto_publicar_linkedin = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "client_portal_conexion_linkedin"

    def __str__(self):
        return f"ConexionLinkedIn({self.workspace_id}, auto={self.auto_publicar_linkedin})"

    @property
    def lista(self):
        """Everything needed to publish is configured (the switch is separate)."""
        return bool(self.composio_connected_account_id and self.organizacion_urn)


class PublicacionLinkedIn(models.Model):
    """Cronopios: one automatic LinkedIn attempt for a piece. The UNIQUE
    constraint on ``platform_post`` is the last line of defence against a double
    post: a second attempt for the same piece cannot even be recorded, so it is
    never sent. There are no automatic retries."""

    class Estado(models.TextChoices):
        PUBLICANDO = "publicando", "Publicando"
        PUBLICADA = "publicada", "Publicada"
        FALLIDA = "fallida", "Fallida"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    platform_post = models.OneToOneField(
        "composer.PlatformPost",
        on_delete=models.CASCADE,
        related_name="publicacion_linkedin",
    )
    estado = models.CharField(max_length=12, choices=Estado.choices, default=Estado.PUBLICANDO)
    post_urn = models.CharField(max_length=255, blank=True, default="")
    post_url = models.URLField(max_length=500, blank=True, default="")
    error = models.TextField(blank=True, default="")
    # Set when the outcome is unknown (e.g. the connection dropped after the
    # request left): the post may or may not exist, so a person must look.
    resultado_incierto = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "client_portal_publicacion_linkedin"

    def __str__(self):
        return f"PublicacionLinkedIn({self.platform_post_id}, {self.estado})"


class ConexionMeta(models.Model):
    """Cronopios: how one client workspace publishes to Instagram or Facebook.

    The channel the client approves pieces on is a validation placeholder (no
    token). ``cuenta_real`` is the account connected through BrightBean's normal
    Meta login (Settings > connect account) that actually holds the token; the
    existing Facebook/Instagram providers publish with it. One row per workspace
    and network. ``auto_publicar`` is OFF by default: while off, the piece keeps
    showing in the 08:00 manual-publishing email exactly as before.
    """

    class Red(models.TextChoices):
        INSTAGRAM = "instagram", "Instagram"
        FACEBOOK = "facebook", "Facebook"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        related_name="conexiones_meta",
    )
    red = models.CharField(max_length=12, choices=Red.choices)
    cuenta_real = models.ForeignKey(
        "social_accounts.SocialAccount",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    auto_publicar = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "client_portal_conexion_meta"
        constraints = [
            models.UniqueConstraint(fields=["workspace", "red"], name="uniq_conexion_meta_ws_red"),
        ]

    def __str__(self):
        return f"ConexionMeta({self.workspace_id}, {self.red}, auto={self.auto_publicar})"

    @property
    def lista(self):
        """A real, connected account with a token is linked (the switch is separate)."""
        cuenta = self.cuenta_real
        return bool(
            cuenta is not None
            and cuenta.connection_status == "connected"
            and cuenta.oauth_access_token
            and not cuenta.is_validation_placeholder
        )


class PublicacionMeta(models.Model):
    """Cronopios: one automatic Instagram/Facebook attempt for a piece. The UNIQUE
    ``platform_post`` is the last defence against a double post. No automatic retries."""

    class Estado(models.TextChoices):
        PUBLICANDO = "publicando", "Publicando"
        PUBLICADA = "publicada", "Publicada"
        FALLIDA = "fallida", "Fallida"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    platform_post = models.OneToOneField(
        "composer.PlatformPost",
        on_delete=models.CASCADE,
        related_name="publicacion_meta",
    )
    estado = models.CharField(max_length=12, choices=Estado.choices, default=Estado.PUBLICANDO)
    post_id = models.CharField(max_length=255, blank=True, default="")
    post_url = models.URLField(max_length=500, blank=True, default="")
    error = models.TextField(blank=True, default="")
    # The outcome is unknown (connection cut, 5xx...): the post may exist.
    resultado_incierto = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "client_portal_publicacion_meta"

    def __str__(self):
        return f"PublicacionMeta({self.platform_post_id}, {self.estado})"
