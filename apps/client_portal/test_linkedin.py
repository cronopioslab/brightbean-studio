"""Tests for automatic LinkedIn publishing (Composio). Composio is ALWAYS replaced
by a fake: nothing here can reach LinkedIn or Composio."""

import datetime as dt
from io import StringIO
from unittest import mock

from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.approvals.models import ApprovalAction
from apps.approvals.services import approve_post, request_hold, resume_hold
from apps.client_portal.linkedin import (
    ComposioError,
    ComposioLinkedIn,
    EstadoConexion,
    ResultadoInciertoError,
    aprobada_por_cliente,
    interpretar_respuesta,
    motivo_manual,
    url_de_post,
)
from apps.client_portal.models import ConexionLinkedIn, PublicacionLinkedIn
from apps.client_portal.test_cronopios import CronopiosPortalBase
from apps.composer.models import PlatformPost
from apps.composer.services import create_post, publish_blocker
from apps.media_library.models import MediaAsset
from apps.social_accounts.models import SocialAccount

CMD = "apps.client_portal.management.commands.publicar_linkedin.ComposioLinkedIn"
URN_PAGINA = "urn:li:organization:111222333"


class FakeComposio:
    """Records every publish; can be told to fail."""

    def __init__(self, error=None):
        self.llamadas = []
        self.error = error
        self.al_publicar = None  # optional hook, called mid-publish

    def publicar(self, **kwargs):
        self.llamadas.append(kwargs)
        if self.al_publicar:
            self.al_publicar()
        if self.error:
            raise self.error
        from apps.client_portal.linkedin import Publicado

        return Publicado(urn="urn:li:share:7000000000000000001", url=url_de_post("urn:li:share:7000000000000000001"))


class LinkedInBase(CronopiosPortalBase):
    def setUp(self):
        super().setUp()
        self.linkedin = SocialAccount.objects.create(
            workspace=self.workspace,
            platform="linkedin_company",
            account_platform_id=SocialAccount.VALIDATION_PLACEHOLDER_PREFIX + "linkedin",
            account_name="LinkedIn demo (validación)",
        )
        self.conexion = ConexionLinkedIn.objects.create(
            workspace=self.workspace,
            composio_user_id="cronopios-test",
            composio_connected_account_id="ca_test",
            organizacion_urn=URN_PAGINA,
        )
        self.pasado = timezone.now() - dt.timedelta(minutes=10)

    def pieza(self, caption="Texto de la pieza", *, por="client", proponer=None, cuenta=None, medios=()):
        """A LinkedIn piece, approved by the client (default) or by the team."""
        post = create_post(
            workspace=self.workspace,
            social_account=cuenta or self.linkedin,
            caption=caption,
            author=self.owner,
            proposed_publish_at=proponer or self.pasado,
            media_asset_ids=[m.id for m in medios] or None,
        )
        post = post[0] if isinstance(post, tuple) else post
        self._to_client(post)  # submit + internal approval -> pending_client
        approve_post(post, self.client_user if por == "client" else self.owner, self.workspace)
        return post.platform_posts.get()

    def imagen(self, nombre="foto.jpg", mime="image/jpeg", tipo="image"):
        return MediaAsset.objects.create(
            organization=self.org,
            workspace=self.workspace,
            file=SimpleUploadedFile(nombre, b"x", content_type=mime),
            filename=nombre,
            media_type=tipo,
            mime_type=mime,
            file_size=1,
        )

    def correr(self, fake=None, **opts):
        fake = fake or FakeComposio()
        salida = StringIO()
        with mock.patch(CMD, return_value=fake):
            call_command("publicar_linkedin", stdout=salida, **opts)
        return fake, salida.getvalue()

    def prender(self):
        self.conexion.auto_publicar_linkedin = True
        self.conexion.save()


class ClientApprovalRuleTests(LinkedInBase):
    def test_client_approval_counts(self):
        self.assertTrue(aprobada_por_cliente(self.pieza()))

    def test_team_approving_on_the_clients_behalf_does_not_count(self):
        self.assertFalse(aprobada_por_cliente(self.pieza(por="team")))

    def test_hold_lifted_by_the_team_does_not_count(self):
        pp = self.pieza()
        request_hold(pp, self.client_user, self.workspace, "esperá")
        pp.refresh_from_db()
        resume_hold(pp, self.owner, self.workspace)
        pp.refresh_from_db()
        self.assertEqual(pp.status, "approved")
        self.assertFalse(aprobada_por_cliente(pp))

    def test_a_newer_entry_after_the_approval_cancels_it(self):
        pp = self.pieza()
        ApprovalAction.objects.create(post=pp.post, platform_post=pp, user=self.owner, action="resubmitted")
        self.assertFalse(aprobada_por_cliente(pp))


class PublishesTests(LinkedInBase):
    def test_publishes_client_approved_due_piece(self):
        self.prender()
        pp = self.pieza("Hola LinkedIn")
        mail.outbox.clear()
        fake, _ = self.correr()

        self.assertEqual(len(fake.llamadas), 1)
        llamada = fake.llamadas[0]
        self.assertEqual(llamada["autor_urn"], URN_PAGINA)
        self.assertEqual(llamada["texto"], "Hola LinkedIn")
        self.assertEqual(llamada["connected_account_id"], "ca_test")
        pp.refresh_from_db()
        self.assertEqual(pp.status, "published")
        self.assertEqual(pp.platform_post_id, "urn:li:share:7000000000000000001")
        self.assertIsNotNone(pp.published_at)
        reg = pp.publicacion_linkedin
        self.assertEqual(reg.estado, "publicada")
        self.assertIn("linkedin.com/feed/update/urn:li:share:7000000000000000001", reg.post_url)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Publicada en LinkedIn", mail.outbox[0].subject)
        self.assertIn(reg.post_url, mail.outbox[0].body)
        self.assertEqual(mail.outbox[0].to, ["owner@example.com"])

    def test_images_are_sent_as_public_media_urls_in_order(self):
        self.prender()
        a, b = self.imagen("uno.jpg"), self.imagen("dos.png", "image/png")
        self.pieza(medios=[a, b])
        fake, _ = self.correr()
        urls = fake.llamadas[0]["imagenes_urls"]
        self.assertEqual(len(urls), 2)
        self.assertTrue(urls[0].startswith("http") and "uno" in urls[0])
        self.assertTrue("dos" in urls[1])

    def test_only_client_approved_pieces(self):
        self.prender()
        pp = self.pieza(por="team")
        fake, _ = self.correr()
        self.assertEqual(fake.llamadas, [])
        pp.refresh_from_db()
        self.assertEqual(pp.status, "approved")

    def test_pieces_still_pending_the_client_are_not_touched(self):
        self.prender()
        post = create_post(
            workspace=self.workspace,
            social_account=self.linkedin,
            caption="x",
            author=self.owner,
            proposed_publish_at=self.pasado,
        )
        post = post[0] if isinstance(post, tuple) else post
        self._to_client(post)
        fake, _ = self.correr()
        self.assertEqual(fake.llamadas, [])
        self.assertEqual(post.platform_posts.get().status, "pending_client")

    def test_time_not_reached_yet(self):
        self.prender()
        pp = self.pieza(proponer=timezone.now() + dt.timedelta(hours=2))
        fake, _ = self.correr()
        self.assertEqual(fake.llamadas, [])
        pp.refresh_from_db()
        self.assertEqual(pp.status, "approved")

    def test_a_piece_overdue_by_days_is_not_published_by_surprise(self):
        self.prender()
        pp = self.pieza(proponer=timezone.now() - dt.timedelta(days=3))
        fake, _ = self.correr()
        self.assertEqual(fake.llamadas, [])
        pp.refresh_from_db()
        self.assertEqual(pp.status, "approved")

    def test_switch_is_off_by_default(self):
        self.assertFalse(ConexionLinkedIn.objects.get().auto_publicar_linkedin)
        pp = self.pieza()
        fake, _ = self.correr()
        self.assertEqual(fake.llamadas, [])
        pp.refresh_from_db()
        self.assertEqual(pp.status, "approved")
        self.assertFalse(PublicacionLinkedIn.objects.exists())

    def test_validation_channels_stay_blocked_and_other_networks_are_untouched(self):
        self.prender()
        # the normal scheduling path still refuses a validation channel
        self.assertIn("validación", publish_blocker(self.linkedin, media_types=set()))
        # an approved Instagram validation piece is never picked up
        ig = self.pieza(cuenta=self.account)
        # a LinkedIn account that is really connected belongs to the normal engine
        real = SocialAccount.objects.create(
            workspace=self.workspace, platform="linkedin_company", account_platform_id="12345", account_name="Real"
        )
        pieza_real = self.pieza(cuenta=real)
        fake, _ = self.correr()
        self.assertEqual(fake.llamadas, [])
        ig.refresh_from_db()
        pieza_real.refresh_from_db()
        self.assertEqual((ig.status, pieza_real.status), ("approved", "approved"))

    def test_other_workspace_without_config_is_untouched(self):
        from apps.workspaces.models import Workspace

        self.prender()
        otro = Workspace.objects.create(
            organization=self.org, name="Otro", approval_workflow_mode="required_internal_and_client"
        )
        self.assertFalse(ConexionLinkedIn.objects.filter(workspace=otro).exists())
        fake, _ = self.correr()
        self.assertEqual(fake.llamadas, [])


class IdempotencyTests(LinkedInBase):
    def test_second_run_does_not_publish_again(self):
        self.prender()
        self.pieza()
        fake, _ = self.correr()
        self.correr(fake)
        self.assertEqual(len(fake.llamadas), 1)

    def test_a_run_started_while_another_is_publishing_skips_the_piece(self):
        self.prender()
        pp = self.pieza()
        fake = FakeComposio()
        dentro = []

        def reentrar():
            # mid-publish, a second cron tick fires: it must see 'publishing'
            segundo = FakeComposio()
            dentro.append(segundo)
            with mock.patch(CMD, return_value=segundo):
                call_command("publicar_linkedin", stdout=StringIO())

        fake.al_publicar = reentrar
        self.correr(fake)
        self.assertEqual(len(fake.llamadas), 1)
        self.assertEqual(dentro[0].llamadas, [])
        pp.refresh_from_db()
        self.assertEqual(pp.status, "published")

    def test_existing_attempt_record_blocks_a_second_attempt(self):
        self.prender()
        pp = self.pieza()
        PublicacionLinkedIn.objects.create(platform_post=pp, estado="fallida")
        fake, _ = self.correr()
        self.assertEqual(fake.llamadas, [])
        self.assertIn("intento automático", motivo_manual(pp, self.conexion))

    def test_piece_already_publishing_is_never_picked_up(self):
        self.prender()
        pp = self.pieza()
        pp.transition_to("publishing")
        pp.save(update_fields=[*PlatformPost.TRANSITION_FIELDS, "updated_at"])
        fake, _ = self.correr()
        self.assertEqual(fake.llamadas, [])


class FailureTests(LinkedInBase):
    def test_failure_marks_failed_saves_reason_emails_and_is_not_retried(self):
        self.prender()
        pp = self.pieza()
        mail.outbox.clear()
        fake = FakeComposio(error=ComposioError("LinkedIn rechazó la imagen"))
        self.correr(fake)
        pp.refresh_from_db()
        self.assertEqual(pp.status, "failed")
        self.assertIn("rechazó la imagen", pp.publish_error)
        self.assertEqual(pp.publicacion_linkedin.estado, "fallida")
        self.assertFalse(pp.publicacion_linkedin.resultado_incierto)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("No se pudo publicar en LinkedIn", mail.outbox[0].subject)
        self.assertIn("rechazó la imagen", mail.outbox[0].body)
        self.correr(fake)  # next cron tick
        self.assertEqual(len(fake.llamadas), 1)

    def test_uncertain_outcome_is_flagged_and_warns_to_check_the_page(self):
        self.prender()
        pp = self.pieza()
        mail.outbox.clear()
        self.correr(FakeComposio(error=ResultadoInciertoError("se cortó la conexión")))
        pp.refresh_from_db()
        self.assertEqual(pp.status, "failed")
        self.assertTrue(pp.publicacion_linkedin.resultado_incierto)
        self.assertIn("no se sabe si LinkedIn", mail.outbox[0].body)

    def test_unexpected_exception_is_treated_as_uncertain(self):
        self.prender()
        pp = self.pieza()
        self.correr(FakeComposio(error=RuntimeError("boom")))
        pp.refresh_from_db()
        self.assertEqual(pp.status, "failed")
        self.assertTrue(pp.publicacion_linkedin.resultado_incierto)


class DryRunTests(LinkedInBase):
    def test_dry_run_shows_what_it_would_publish_and_changes_nothing(self):
        self.prender()
        pp = self.pieza("Texto para ver", medios=[self.imagen("portada.jpg")])
        mail.outbox.clear()
        fake = FakeComposio()
        with mock.patch(CMD, return_value=fake) as clase:
            salida = StringIO()
            call_command("publicar_linkedin", dry_run=True, stdout=salida)
        texto = salida.getvalue()
        clase.assert_not_called()  # Composio is not even instantiated
        self.assertEqual(fake.llamadas, [])
        self.assertIn("publicaría", texto)
        self.assertIn(URN_PAGINA, texto)
        self.assertIn("Texto para ver", texto)
        self.assertIn("portada", texto)
        pp.refresh_from_db()
        self.assertEqual(pp.status, "approved")
        self.assertFalse(PublicacionLinkedIn.objects.exists())
        self.assertEqual(mail.outbox, [])

    def test_dry_run_with_switch_off_is_silent_unless_asked(self):
        self.pieza()
        _, salida = self.correr(dry_run=True)
        self.assertIn("No hay piezas", salida)
        _, salida = self.correr(dry_run=True, incluir_apagados=True)
        self.assertIn("APAGADO", salida)

    def test_include_switched_off_is_refused_outside_dry_run(self):
        with self.assertRaises(CommandError):
            call_command("publicar_linkedin", incluir_apagados=True, stdout=StringIO())

    def test_dry_run_explains_manual_pieces(self):
        self.prender()
        self.pieza(medios=[self.imagen("clip.mp4", "video/mp4", "video")])
        _, salida = self.correr(dry_run=True)
        self.assertIn("MANUAL", salida)
        self.assertIn("videos", salida)

    def test_dry_run_flags_team_approved_pieces(self):
        self.prender()
        self.pieza(por="team")
        _, salida = self.correr(dry_run=True)
        self.assertIn("no es del cliente", salida)


class UnsupportedFallsBackToManualTests(LinkedInBase):
    def test_reasons(self):
        casos = {
            "videos": self.imagen("v.mp4", "video/mp4", "video"),
            "documentos": self.imagen("d.pdf", "application/pdf", "document"),
        }
        for palabra, asset in casos.items():
            pp = self.pieza(f"pieza {palabra}", medios=[asset])
            self.assertIn(palabra, motivo_manual(pp, self.conexion))
        largo = self.pieza("x" * 3001)
        self.assertIn("3000", motivo_manual(largo, self.conexion))
        self.assertIn("no está conectada", motivo_manual(self.pieza(), ConexionLinkedIn(workspace=self.workspace)))
        self.conexion.organizacion_urn = "cualquier cosa"
        self.assertIn("no es válido", motivo_manual(self.pieza(), self.conexion))

    def test_unsupported_piece_is_not_published_and_shows_in_the_morning_email_with_a_note(self):
        self.prender()
        pdf = self.imagen("carrusel.pdf", "application/pdf", "document")
        pp = self.pieza("Carrusel", medios=[pdf])
        fake, _ = self.correr()
        self.assertEqual(fake.llamadas, [])
        pp.refresh_from_db()
        self.assertEqual(pp.status, "approved")
        mail.outbox.clear()
        call_command("aviso_publicar", stdout=StringIO())
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Carrusel", mail.outbox[0].body)
        self.assertIn("no se publica sola en LinkedIn porque los documentos", mail.outbox[0].body)


class MorningNoticeTests(LinkedInBase):
    def aviso(self):
        mail.outbox.clear()
        call_command("aviso_publicar", stdout=StringIO())
        return mail.outbox[0].body if mail.outbox else ""

    def test_switch_off_piece_is_listed_exactly_as_before(self):
        self.pieza("Texto manual", proponer=timezone.now() - dt.timedelta(minutes=1))
        cuerpo = self.aviso()
        self.assertIn("Texto manual", cuerpo)
        self.assertNotIn("LinkedIn porque", cuerpo)

    def test_switch_on_piece_that_will_publish_itself_is_not_listed(self):
        self.prender()
        self.pieza("La publica la máquina", proponer=timezone.now() - dt.timedelta(minutes=1))
        self.assertEqual(self.aviso(), "")

    def test_switch_on_piece_stuck_for_over_an_hour_is_listed_with_a_warning(self):
        self.prender()
        self.pieza("Se quedó", proponer=timezone.now() - dt.timedelta(hours=2))
        cuerpo = self.aviso()
        self.assertIn("Se quedó", cuerpo)
        self.assertIn("debió publicarse sola", cuerpo)

    def test_team_approved_piece_is_listed_with_a_note(self):
        self.prender()
        self.pieza("Aprobó el equipo", por="team", proponer=timezone.now() - dt.timedelta(minutes=1))
        cuerpo = self.aviso()
        self.assertIn("Aprobó el equipo", cuerpo)
        self.assertIn("no es del cliente", cuerpo)


class ConectarLinkedInTests(LinkedInBase):
    def setUp(self):
        super().setUp()
        self.conexion.delete()

    def correr(self, *args, estado=None, enlace=("https://connect.example/abc", "ca_nueva")):
        fake = mock.Mock()
        fake.estado.return_value = estado or EstadoConexion()
        fake.crear_enlace.return_value = enlace
        salida = StringIO()
        with mock.patch("apps.client_portal.management.commands.conectar_linkedin.ComposioLinkedIn", return_value=fake):
            call_command("conectar_linkedin", *args, stdout=salida)
        return fake, salida.getvalue()

    def test_creates_the_link_and_leaves_the_switch_off(self):
        fake, salida = self.correr("--espacio", "Cliente")
        self.assertIn("https://connect.example/abc", salida)
        conexion = ConexionLinkedIn.objects.get(workspace=self.workspace)
        self.assertFalse(conexion.auto_publicar_linkedin)
        self.assertEqual(conexion.composio_connected_account_id, "ca_nueva")
        self.assertTrue(conexion.composio_user_id.startswith("cronopios-"))
        self.assertNotIn(str(self.workspace.name), conexion.composio_user_id)

    def test_active_connection_is_shown_and_no_new_link_is_made(self):
        fake, salida = self.correr("--espacio", "Cliente", estado=EstadoConexion(id="ca_ok", estado="ACTIVE"))
        fake.crear_enlace.assert_not_called()
        self.assertIn("ACTIVE", salida)
        self.assertEqual(ConexionLinkedIn.objects.get().composio_connected_account_id, "ca_ok")

    def test_page_urn_is_validated_and_accepts_a_bare_number(self):
        self.correr("--espacio", "Cliente", "--urn-pagina", "987654")
        self.assertEqual(ConexionLinkedIn.objects.get().organizacion_urn, "urn:li:organization:987654")
        with self.assertRaises(CommandError):
            self.correr("--espacio", "Cliente", "--urn-pagina", "urn:li:person:abc")

    def test_switch_cannot_be_turned_on_without_an_active_connection_and_a_page(self):
        with self.assertRaises(CommandError):
            self.correr("--espacio", "Cliente", "--auto-publicar", "si")
        self.assertFalse(ConexionLinkedIn.objects.get().auto_publicar_linkedin)

    def test_switch_can_be_turned_on_explicitly_when_everything_is_ready(self):
        self.correr("--espacio", "Cliente", "--urn-pagina", "55", estado=EstadoConexion(id="ca_ok", estado="ACTIVE"))
        self.correr("--espacio", "Cliente", "--auto-publicar", "si", estado=EstadoConexion(id="ca_ok", estado="ACTIVE"))
        self.assertTrue(ConexionLinkedIn.objects.get().auto_publicar_linkedin)
        self.correr("--espacio", "Cliente", "--auto-publicar", "no", estado=EstadoConexion(id="ca_ok", estado="ACTIVE"))
        self.assertFalse(ConexionLinkedIn.objects.get().auto_publicar_linkedin)

    def test_unknown_workspace(self):
        with self.assertRaises(CommandError):
            self.correr("--espacio", "No existe")


class AdapterTests(TestCase):
    def test_reads_post_urn_from_the_documented_response(self):
        r = interpretar_respuesta(
            {"successful": True, "data": {"x_restli_id": "urn:li:share:1", "id": "urn:li:share:1"}}
        )
        self.assertEqual(r.urn, "urn:li:share:1")
        self.assertEqual(r.url, "https://www.linkedin.com/feed/update/urn:li:share:1/")

    def test_unsuccessful_is_a_plain_failure(self):
        with self.assertRaises(ComposioError) as ctx:
            interpretar_respuesta({"successful": False, "error": "403 w_organization_social"})
        self.assertNotIsInstance(ctx.exception, ResultadoInciertoError)

    def test_success_without_an_id_is_uncertain_not_a_failure(self):
        with self.assertRaises(ResultadoInciertoError):
            interpretar_respuesta({"successful": True, "data": {}})

    @override_settings(COMPOSIO_API_KEY="")
    def test_missing_api_key_fails_before_anything_is_sent(self):
        with self.assertRaises(ComposioError) as ctx:
            ComposioLinkedIn().publicar(
                user_id="u", connected_account_id="c", autor_urn=URN_PAGINA, texto="t", imagenes_urls=[]
            )
        self.assertNotIsInstance(ctx.exception, ResultadoInciertoError)
        self.assertIn("COMPOSIO_API_KEY", str(ctx.exception))

    def test_a_dropped_call_is_uncertain_and_images_enable_auto_upload(self):
        sdk = mock.Mock()
        sdk.tools.execute.side_effect = TimeoutError("timeout")
        with mock.patch("composio.Composio", return_value=sdk) as clase, self.assertRaises(ResultadoInciertoError):
            ComposioLinkedIn(api_key="k").publicar(
                user_id="u",
                connected_account_id="c",
                autor_urn=URN_PAGINA,
                texto="t",
                imagenes_urls=["https://x.example/media/a.jpg"],
            )
        self.assertTrue(clase.call_args.kwargs["dangerously_allow_auto_upload_download_files"])
        args = sdk.tools.execute.call_args
        self.assertEqual(args.args[0], "LINKEDIN_CREATE_LINKED_IN_POST")
        self.assertEqual(args.kwargs["arguments"]["author"], URN_PAGINA)
        self.assertEqual(args.kwargs["arguments"]["images"], ["https://x.example/media/a.jpg"])
        self.assertEqual(args.kwargs["connected_account_id"], "c")
