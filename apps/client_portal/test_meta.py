"""Tests for automatic Instagram / Facebook publishing. Meta is ALWAYS replaced by a
fake (the publisher, or the provider underneath the adapter): nothing here can
reach Meta."""

import datetime as dt
from io import StringIO
from unittest import mock

from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from apps.approvals.models import ApprovalAction
from apps.approvals.services import approve_post
from apps.client_portal.meta import (
    MetaError,
    PublicadoMeta,
    PublicadorMeta,
    ResultadoInciertoMetaError,
    motivo_manual_meta,
)
from apps.client_portal.models import ConexionMeta, PublicacionMeta
from apps.client_portal.test_cronopios import CronopiosPortalBase
from apps.composer.models import PlatformPost
from apps.composer.services import create_post, publish_blocker
from apps.media_library.models import MediaAsset
from apps.social_accounts.models import SocialAccount
from providers.exceptions import APIError, PublishError, RateLimitError
from providers.types import PostType, PublishResult

CMD = "apps.client_portal.management.commands.publicar_meta.PublicadorMeta"


class FakePublicador:
    """Records every publish; can be told to fail."""

    def __init__(self, error=None):
        self.llamadas = []
        self.error = error
        self.al_publicar = None

    def publicar(self, **kwargs):
        self.llamadas.append(kwargs)
        if self.al_publicar:
            self.al_publicar()
        if self.error:
            raise self.error
        return PublicadoMeta(post_id="17900000000000001", url="https://www.instagram.com/p/ABC/")


class MetaBase(CronopiosPortalBase):
    def setUp(self):
        super().setUp()
        # self.account is the Instagram validation channel (from the base class)
        self.facebook = SocialAccount.objects.create(
            workspace=self.workspace,
            platform="facebook",
            account_platform_id=SocialAccount.VALIDATION_PLACEHOLDER_PREFIX + "facebook",
            account_name="Facebook (validación)",
        )
        self.ig_real = SocialAccount.objects.create(
            workspace=self.workspace,
            platform="instagram",
            account_platform_id="17841400000000000",
            account_name="Instagram real",
            oauth_access_token="token-de-prueba",
            connection_status="connected",
        )
        self.fb_real = SocialAccount.objects.create(
            workspace=self.workspace,
            platform="facebook",
            account_platform_id="100000000000000",
            account_name="Página real",
            oauth_access_token="token-de-prueba",
            connection_status="connected",
        )
        self.con_ig = ConexionMeta.objects.create(workspace=self.workspace, red="instagram", cuenta_real=self.ig_real)
        self.con_fb = ConexionMeta.objects.create(workspace=self.workspace, red="facebook", cuenta_real=self.fb_real)
        self.pasado = timezone.now() - dt.timedelta(minutes=10)

    def prender(self, *redes):
        ConexionMeta.objects.filter(red__in=redes or ("instagram", "facebook")).update(auto_publicar=True)

    def jpg(self, nombre="foto.jpg", ancho=1080, alto=1080, mime="image/jpeg", tipo="image", peso=1000):
        return MediaAsset.objects.create(
            organization=self.org,
            workspace=self.workspace,
            file=SimpleUploadedFile(nombre, b"x", content_type=mime),
            filename=nombre,
            media_type=tipo,
            mime_type=mime,
            file_size=peso,
            width=ancho,
            height=alto,
        )

    def pieza(self, caption="Texto de la pieza", *, cuenta=None, por="client", proponer=None, medios=(), extra=None):
        post = create_post(
            workspace=self.workspace,
            social_account=cuenta or self.account,
            caption=caption,
            author=self.owner,
            proposed_publish_at=proponer or self.pasado,
            media_asset_ids=[m.id for m in medios] or None,
        )
        post = post[0] if isinstance(post, tuple) else post
        self._to_client(post)
        approve_post(post, self.client_user if por == "client" else self.owner, self.workspace)
        pp = post.platform_posts.get()
        if extra:
            pp.platform_extra = extra
            pp.save(update_fields=["platform_extra"])
        return pp

    def correr(self, fake=None, **opts):
        fake = fake or FakePublicador()
        salida = StringIO()
        with mock.patch(CMD, return_value=fake):
            call_command("publicar_meta", stdout=salida, **opts)
        return fake, salida.getvalue()


class PublishesTests(MetaBase):
    def test_publishes_a_client_approved_instagram_image_with_the_real_account(self):
        self.prender("instagram")
        pp = self.pieza("Hola Instagram", medios=[self.jpg("uno.jpg")])
        mail.outbox.clear()
        fake, _ = self.correr()

        self.assertEqual(len(fake.llamadas), 1)
        llamada = fake.llamadas[0]
        self.assertEqual(llamada["cuenta"], self.ig_real)  # the account with the token, not the placeholder
        self.assertEqual(llamada["texto"], "Hola Instagram")
        self.assertEqual(len(llamada["urls"]), 1)
        self.assertTrue(llamada["urls"][0].startswith("http") and "uno" in llamada["urls"][0])
        self.assertEqual(llamada["tipos"], ["image"])
        pp.refresh_from_db()
        self.assertEqual(pp.status, "published")
        self.assertEqual(pp.platform_post_id, "17900000000000001")
        self.assertIsNotNone(pp.published_at)
        self.assertEqual(pp.publicacion_meta.estado, "publicada")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Publicada en Instagram", mail.outbox[0].subject)
        self.assertEqual(mail.outbox[0].to, ["owner@example.com"])

    def test_publishes_a_facebook_text_only_post_with_the_page_account(self):
        self.prender("facebook")
        pp = self.pieza("Solo texto para Facebook", cuenta=self.facebook)
        fake, _ = self.correr()
        self.assertEqual(len(fake.llamadas), 1)
        self.assertEqual(fake.llamadas[0]["cuenta"], self.fb_real)
        self.assertEqual(fake.llamadas[0]["urls"], [])
        pp.refresh_from_db()
        self.assertEqual(pp.status, "published")

    def test_each_network_follows_its_own_switch(self):
        self.prender("facebook")
        ig = self.pieza("ig", medios=[self.jpg()])
        fb = self.pieza("fb", cuenta=self.facebook)
        fake, _ = self.correr()
        self.assertEqual(len(fake.llamadas), 1)
        ig.refresh_from_db()
        fb.refresh_from_db()
        self.assertEqual((ig.status, fb.status), ("approved", "published"))

    def test_red_filter(self):
        self.prender()
        self.pieza("ig", medios=[self.jpg()])
        self.pieza("fb", cuenta=self.facebook)
        fake, _ = self.correr(red="facebook")
        self.assertEqual([c["cuenta"] for c in fake.llamadas], [self.fb_real])

    def test_only_client_approved_pieces(self):
        self.prender()
        pp = self.pieza(por="team", medios=[self.jpg()])
        fake, _ = self.correr()
        self.assertEqual(fake.llamadas, [])
        pp.refresh_from_db()
        self.assertEqual(pp.status, "approved")

    def test_time_not_reached_and_stale_pieces(self):
        self.prender()
        futuro = self.pieza(proponer=timezone.now() + dt.timedelta(hours=2), medios=[self.jpg()])
        viejo = self.pieza(proponer=timezone.now() - dt.timedelta(days=3), medios=[self.jpg("b.jpg")])
        fake, _ = self.correr()
        self.assertEqual(fake.llamadas, [])
        futuro.refresh_from_db()
        viejo.refresh_from_db()
        self.assertEqual((futuro.status, viejo.status), ("approved", "approved"))

    def test_switch_is_off_by_default(self):
        self.assertFalse(ConexionMeta.objects.filter(auto_publicar=True).exists())
        pp = self.pieza(medios=[self.jpg()])
        fake, _ = self.correr()
        self.assertEqual(fake.llamadas, [])
        pp.refresh_from_db()
        self.assertEqual(pp.status, "approved")
        self.assertFalse(PublicacionMeta.objects.exists())

    def test_validation_channels_stay_blocked_and_real_accounts_belong_to_the_engine(self):
        self.prender()
        self.assertIn("validación", publish_blocker(self.account, media_types=set()))
        # a piece on the REAL account is the normal engine's business, never ours
        pieza_real = self.pieza(cuenta=self.ig_real, medios=[self.jpg()])
        fake, _ = self.correr()
        self.assertEqual(fake.llamadas, [])
        pieza_real.refresh_from_db()
        self.assertEqual(pieza_real.status, "approved")

    def test_linkedin_and_blog_channels_are_not_touched(self):
        self.prender()
        li = SocialAccount.objects.create(
            workspace=self.workspace,
            platform="linkedin_company",
            account_platform_id=SocialAccount.VALIDATION_PLACEHOLDER_PREFIX + "linkedin",
            account_name="LinkedIn",
        )
        pp = self.pieza(cuenta=li)
        fake, _ = self.correr()
        self.assertEqual(fake.llamadas, [])
        pp.refresh_from_db()
        self.assertEqual(pp.status, "approved")

    def test_daily_cap_keeps_the_piece_waiting_without_failing_it(self):
        self.prender("instagram")
        with self.settings(META_AUTO_MAX_POR_DIA=1):
            primera = self.pieza("uno", medios=[self.jpg("a.jpg")])
            segunda = self.pieza("dos", medios=[self.jpg("b.jpg")])
            fake, _ = self.correr()
        self.assertEqual(len(fake.llamadas), 1)
        primera.refresh_from_db()
        segunda.refresh_from_db()
        self.assertEqual(sorted([primera.status, segunda.status]), ["approved", "published"])


class ManualFallbackTests(MetaBase):
    def motivo(self, pp, red="instagram"):
        return motivo_manual_meta(pp, ConexionMeta.objects.get(workspace=self.workspace, red=red))

    def test_instagram_reasons(self):
        casos = [
            ("no es JPEG", self.pieza(medios=[self.jpg("a.png", mime="image/png")])),
            ("8 MB", self.pieza(medios=[self.jpg("b.jpg", peso=9 * 1024 * 1024)])),
            ("proporción", self.pieza(medios=[self.jpg("c.jpg", ancho=3000, alto=1000)])),
            ("necesita al menos una imagen", self.pieza("solo texto")),
            ("2200", self.pieza("x" * 2201, medios=[self.jpg("d.jpg")])),
            ("hashtags", self.pieza(" ".join(f"#t{i}" for i in range(31)), medios=[self.jpg("e.jpg")])),
            ("videos", self.pieza(medios=[self.jpg("v.mp4", mime="video/mp4", tipo="video")])),
            ("reels, historias", self.pieza(medios=[self.jpg("f.jpg")], extra={"post_type": "reel"})),
        ]
        for esperado, pp in casos:
            self.assertIn(esperado, self.motivo(pp), esperado)

    def test_facebook_reasons_and_what_it_accepts(self):
        self.assertEqual(self.motivo(self.pieza("texto", cuenta=self.facebook), "facebook"), "")
        png = self.pieza(cuenta=self.facebook, medios=[self.jpg("a.png", mime="image/png")])
        self.assertEqual(self.motivo(png, "facebook"), "")
        pesada = self.pieza(cuenta=self.facebook, medios=[self.jpg("b.jpg", peso=5 * 1024 * 1024)])
        self.assertIn("4 MB", self.motivo(pesada, "facebook"))

    def test_connection_problems(self):
        pp = self.pieza(medios=[self.jpg()])
        self.ig_real.connection_status = "disconnected"
        self.ig_real.save()
        self.assertIn("reconectarla", self.motivo(pp))
        self.con_ig.cuenta_real = None
        self.con_ig.save()
        self.assertIn("todavía no está conectada", self.motivo(pp))

    def test_unsupported_piece_is_not_published_and_shows_in_the_morning_email_with_a_note(self):
        self.prender("instagram")
        pp = self.pieza("Un reel", medios=[self.jpg("clip.mp4", mime="video/mp4", tipo="video")])
        fake, _ = self.correr()
        self.assertEqual(fake.llamadas, [])
        pp.refresh_from_db()
        self.assertEqual(pp.status, "approved")
        mail.outbox.clear()
        call_command("aviso_publicar", stdout=StringIO())
        self.assertIn("Un reel", mail.outbox[0].body)
        self.assertIn("no se publica sola en Instagram porque los videos", mail.outbox[0].body)


class IdempotencyAndFailureTests(MetaBase):
    def test_second_run_does_not_publish_again(self):
        self.prender()
        self.pieza(medios=[self.jpg()])
        fake, _ = self.correr()
        self.correr(fake)
        self.assertEqual(len(fake.llamadas), 1)

    def test_a_run_started_while_another_is_publishing_skips_the_piece(self):
        self.prender()
        pp = self.pieza(medios=[self.jpg()])
        fake = FakePublicador()
        segundos = []

        def reentrar():
            segundo = FakePublicador()
            segundos.append(segundo)
            with mock.patch(CMD, return_value=segundo):
                call_command("publicar_meta", stdout=StringIO())

        fake.al_publicar = reentrar
        self.correr(fake)
        self.assertEqual(len(fake.llamadas), 1)
        self.assertEqual(segundos[0].llamadas, [])
        pp.refresh_from_db()
        self.assertEqual(pp.status, "published")

    def test_existing_attempt_record_blocks_a_second_attempt(self):
        self.prender()
        pp = self.pieza(medios=[self.jpg()])
        PublicacionMeta.objects.create(platform_post=pp, estado="fallida")
        fake, _ = self.correr()
        self.assertEqual(fake.llamadas, [])
        self.assertIn("intento automático", motivo_manual_meta(pp, self.con_ig))

    def test_piece_already_publishing_is_never_picked_up(self):
        self.prender()
        pp = self.pieza(medios=[self.jpg()])
        pp.transition_to("publishing")
        pp.save(update_fields=[*PlatformPost.TRANSITION_FIELDS, "updated_at"])
        fake, _ = self.correr()
        self.assertEqual(fake.llamadas, [])

    def test_clear_refusal_marks_failed_saves_reason_emails_and_is_not_retried(self):
        self.prender()
        pp = self.pieza(medios=[self.jpg()])
        mail.outbox.clear()
        fake = FakePublicador(error=MetaError("Instagram rechazó la imagen"))
        self.correr(fake)
        pp.refresh_from_db()
        self.assertEqual(pp.status, "failed")
        self.assertIn("rechazó la imagen", pp.publish_error)
        self.assertFalse(pp.publicacion_meta.resultado_incierto)
        self.assertIn("No se pudo publicar en Instagram", mail.outbox[0].subject)
        self.correr(fake)
        self.assertEqual(len(fake.llamadas), 1)

    def test_uncertain_outcome_is_flagged_and_warns_to_check_the_page(self):
        self.prender()
        pp = self.pieza(medios=[self.jpg()])
        mail.outbox.clear()
        self.correr(FakePublicador(error=ResultadoInciertoMetaError("se cortó")))
        pp.refresh_from_db()
        self.assertEqual(pp.status, "failed")
        self.assertTrue(pp.publicacion_meta.resultado_incierto)
        self.assertIn("no se sabe si Instagram", mail.outbox[0].body)

    def test_unexpected_exception_is_treated_as_uncertain(self):
        self.prender()
        pp = self.pieza(medios=[self.jpg()])
        self.correr(FakePublicador(error=RuntimeError("boom")))
        pp.refresh_from_db()
        self.assertEqual(pp.status, "failed")
        self.assertTrue(pp.publicacion_meta.resultado_incierto)


class DryRunTests(MetaBase):
    def test_dry_run_shows_what_it_would_publish_and_changes_nothing(self):
        self.prender()
        pp = self.pieza("Texto para ver", medios=[self.jpg("portada.jpg")])
        mail.outbox.clear()
        fake = FakePublicador()
        with mock.patch(CMD, return_value=fake) as clase:
            salida = StringIO()
            call_command("publicar_meta", dry_run=True, stdout=salida)
        texto = salida.getvalue()
        clase.assert_not_called()
        self.assertEqual(fake.llamadas, [])
        self.assertIn("publicaría", texto)
        self.assertIn("Instagram real", texto)
        self.assertIn("Texto para ver", texto)
        self.assertIn("portada", texto)
        pp.refresh_from_db()
        self.assertEqual(pp.status, "approved")
        self.assertFalse(PublicacionMeta.objects.exists())
        self.assertEqual(mail.outbox, [])

    def test_dry_run_with_switch_off_is_silent_unless_asked(self):
        self.pieza(medios=[self.jpg()])
        _, salida = self.correr(dry_run=True)
        self.assertIn("No hay piezas", salida)
        _, salida = self.correr(dry_run=True, incluir_apagados=True)
        self.assertIn("APAGADO", salida)

    def test_include_switched_off_is_refused_outside_dry_run(self):
        with self.assertRaises(CommandError):
            call_command("publicar_meta", incluir_apagados=True, stdout=StringIO())

    def test_dry_run_flags_manual_and_team_approved_pieces(self):
        self.prender()
        self.pieza("reel", medios=[self.jpg("v.mp4", mime="video/mp4", tipo="video")])
        self.pieza("equipo", por="team", medios=[self.jpg()])
        _, salida = self.correr(dry_run=True)
        self.assertIn("MANUAL", salida)
        self.assertIn("no es del cliente", salida)


class MorningNoticeTests(MetaBase):
    def aviso(self):
        mail.outbox.clear()
        call_command("aviso_publicar", stdout=StringIO())
        return mail.outbox[0].body if mail.outbox else ""

    def test_switch_off_piece_is_listed_exactly_as_before(self):
        self.pieza("Texto manual", proponer=timezone.now() - dt.timedelta(minutes=1), medios=[self.jpg()])
        cuerpo = self.aviso()
        self.assertIn("Texto manual", cuerpo)
        self.assertNotIn("no se publica sola", cuerpo)

    def test_switch_on_piece_that_will_publish_itself_is_not_listed(self):
        self.prender()
        self.pieza("La publica la máquina", proponer=timezone.now() - dt.timedelta(minutes=1), medios=[self.jpg()])
        self.assertEqual(self.aviso(), "")

    def test_switch_on_piece_stuck_for_over_an_hour_is_listed_with_a_warning(self):
        self.prender()
        self.pieza("Se quedó", proponer=timezone.now() - dt.timedelta(hours=2), medios=[self.jpg()])
        cuerpo = self.aviso()
        self.assertIn("Se quedó", cuerpo)
        self.assertIn("debió publicarse sola", cuerpo)

    def test_team_approved_piece_is_listed_with_a_note(self):
        self.prender()
        self.pieza(
            "Aprobó el equipo", por="team", proponer=timezone.now() - dt.timedelta(minutes=1), medios=[self.jpg()]
        )
        self.assertIn("no es del cliente", self.aviso())


class ConectarMetaTests(MetaBase):
    def setUp(self):
        super().setUp()
        ConexionMeta.objects.all().delete()

    def correr(self, *args):
        salida = StringIO()
        call_command("conectar_meta", "--espacio", "Cliente", *args, stdout=salida)
        return salida.getvalue()

    def test_links_the_only_real_account_and_leaves_the_switch_off(self):
        salida = self.correr("--red", "instagram")
        con = ConexionMeta.objects.get(red="instagram")
        self.assertEqual(con.cuenta_real, self.ig_real)
        self.assertFalse(con.auto_publicar)
        self.assertIn("apagada", salida)

    def test_never_links_the_validation_channel_as_the_real_account(self):
        SocialAccount.objects.filter(id=self.ig_real.id).delete()
        salida = self.correr("--red", "instagram")
        self.assertIsNone(ConexionMeta.objects.get(red="instagram").cuenta_real)
        self.assertIn("sin enlazar", salida)

    def test_asks_to_choose_when_there_are_several(self):
        SocialAccount.objects.create(
            workspace=self.workspace,
            platform="instagram_login",
            account_platform_id="999",
            account_name="Otra",
            oauth_access_token="t",
            connection_status="connected",
        )
        salida = self.correr("--red", "instagram")
        self.assertIn("--cuenta", salida)
        self.assertIsNone(ConexionMeta.objects.get(red="instagram").cuenta_real)

    def test_switch_needs_a_ready_connection_and_a_validation_channel(self):
        self.correr("--red", "facebook")
        SocialAccount.objects.filter(id=self.facebook.id).delete()
        with self.assertRaises(CommandError):
            self.correr("--red", "facebook", "--auto-publicar", "si")
        self.correr("--red", "facebook", "--crear-canal")
        self.correr("--red", "facebook", "--auto-publicar", "si")
        self.assertTrue(ConexionMeta.objects.get(red="facebook").auto_publicar)
        self.correr("--red", "facebook", "--auto-publicar", "no")
        self.assertFalse(ConexionMeta.objects.get(red="facebook").auto_publicar)

    def test_switch_refused_when_the_connection_is_down(self):
        self.correr("--red", "instagram")
        self.ig_real.connection_status = "disconnected"
        self.ig_real.save()
        with self.assertRaises(CommandError):
            self.correr("--red", "instagram", "--auto-publicar", "si")

    def test_unknown_account_and_workspace(self):
        with self.assertRaises(CommandError):
            self.correr("--red", "instagram", "--cuenta", "00000000-0000-0000-0000-000000000000")
        with self.assertRaises(CommandError):
            call_command("conectar_meta", "--espacio", "No existe", "--red", "instagram", stdout=StringIO())


class AdapterTests(MetaBase):
    """The adapter over BrightBean's own providers, with the provider faked."""

    def publicar(self, cuenta, provider, **kw):
        args = dict(cuenta=cuenta, pieza_id="abc", texto="t", urls=["https://x.example/media/a.jpg"], tipos=["image"])
        args.update(kw)
        with mock.patch("apps.publisher.engine._provider_and_access_token", return_value=(provider, "tok")):
            return PublicadorMeta().publicar(**args)

    def provider(self, **kw):
        p = mock.Mock()
        p.publish_post.return_value = PublishResult(platform_post_id="777", url="https://u.example/777")
        for k, v in kw.items():
            setattr(p.publish_post, k, v)
        return p

    def test_instagram_single_image_uses_the_ig_user_id_and_a_stable_key(self):
        p = self.provider()
        r = self.publicar(self.ig_real, p)
        contenido = p.publish_post.call_args.args[1]
        self.assertEqual(p.publish_post.call_args.args[0], "tok")
        self.assertEqual(contenido.post_type, PostType.IMAGE)
        self.assertEqual(contenido.extra, {"ig_user_id": "17841400000000000"})
        self.assertEqual(contenido.idempotency_key, "brightbean-abc")
        self.assertEqual(contenido.media_urls, ["https://x.example/media/a.jpg"])
        self.assertEqual((r.post_id, r.url), ("777", "https://u.example/777"))

    def test_instagram_several_images_is_a_carousel(self):
        p = self.provider()
        self.publicar(self.ig_real, p, urls=["https://x/a.jpg", "https://x/b.jpg"], tipos=["image", "image"])
        self.assertEqual(p.publish_post.call_args.args[1].post_type, PostType.CAROUSEL)

    def test_facebook_uses_the_page_id_and_text_or_photos(self):
        p = self.provider()
        self.publicar(self.fb_real, p, urls=[], tipos=[])
        contenido = p.publish_post.call_args.args[1]
        self.assertEqual((contenido.post_type, contenido.extra), (PostType.TEXT, {"page_id": "100000000000000"}))
        self.publicar(self.fb_real, p)
        self.assertEqual(p.publish_post.call_args.args[1].post_type, PostType.IMAGE)

    def test_clear_refusals_are_plain_failures(self):
        for exc in (
            PublishError("rechazada", retryable=False),
            APIError("mala petición", status_code=400),
            APIError("sin permiso", status_code=403),
            RateLimitError("demasiadas"),
        ):
            with self.assertRaises(MetaError) as ctx:
                self.publicar(self.ig_real, self.provider(side_effect=exc))
            self.assertNotIsInstance(ctx.exception, ResultadoInciertoMetaError, exc)

    def test_everything_else_is_uncertain(self):
        for exc in (
            APIError("caído", status_code=503),
            PublishError("Instagram container processing timed out"),
            TimeoutError("timeout"),
            ConnectionError("corte"),
        ):
            with self.assertRaises(ResultadoInciertoMetaError, msg=repr(exc)):
                self.publicar(self.ig_real, self.provider(side_effect=exc))

    def test_a_result_without_an_id_is_uncertain(self):
        p = self.provider()
        p.publish_post.return_value = PublishResult(platform_post_id="")
        with self.assertRaises(ResultadoInciertoMetaError):
            self.publicar(self.ig_real, p)

    def test_a_token_problem_fails_before_anything_is_sent(self):
        with (
            mock.patch("apps.publisher.engine._provider_and_access_token", side_effect=RuntimeError("sin token")),
            self.assertRaises(MetaError) as ctx,
        ):
            PublicadorMeta().publicar(cuenta=self.ig_real, pieza_id="a", texto="t", urls=[], tipos=[])
        self.assertNotIsInstance(ctx.exception, ResultadoInciertoMetaError)


class ApprovalRuleIsSharedTests(MetaBase):
    def test_a_newer_trail_entry_after_the_clients_approval_blocks_publishing(self):
        self.prender()
        pp = self.pieza(medios=[self.jpg()])
        ApprovalAction.objects.create(post=pp.post, platform_post=pp, user=self.owner, action="resubmitted")
        fake, _ = self.correr()
        self.assertEqual(fake.llamadas, [])
