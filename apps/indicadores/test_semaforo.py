"""Tests del semáforo de atención: colores, experimentos, rezago, volúmenes chicos,
vista del cliente y aislamiento entre clientes."""

import datetime as dt
from io import StringIO

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, TestCase
from django.utils import timezone

from apps.accounts.models import User
from apps.analytics.models import AccountInsightsSnapshot
from apps.client_portal.models import MagicLinkToken
from apps.indicadores import servicios
from apps.indicadores.models import ConfigSemaforo, Experimento, Indicador, PuntoIndicador
from apps.indicadores.servicios import AMARILLO, GRIS, ROJO, VERDE
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

HOY = dt.date(2026, 11, 29)


class Base(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Cronopios")
        self.ws = Workspace.objects.create(organization=self.org, name="Cliente A")
        self.ws_b = Workspace.objects.create(organization=self.org, name="Cliente B")
        self.owner = User.objects.create_user(email="owner@example.com", password="x", tos_accepted_at=timezone.now())
        OrgMembership.objects.create(user=self.owner, organization=self.org, org_role="owner")
        WorkspaceMembership.objects.create(user=self.owner, workspace=self.ws, workspace_role="owner")
        self.cliente = User.objects.create_user(email="cliente@example.com", password=None)
        WorkspaceMembership.objects.create(user=self.cliente, workspace=self.ws, workspace_role="client")

    def indicador(self, ws=None, nombre="Clics", **kw):
        valores = {"workspace": ws or self.ws, "nombre": nombre, "umbral_amarillo": 10, "umbral_rojo": 25}
        valores.update(kw)
        return Indicador.objects.create(**valores)

    def serie(self, ind, actual, anterior, hoy=HOY, hasta_dia=None, n=None):
        """Un valor por día: ``actual`` en la ventana actual y ``anterior`` en la previa."""
        n = n or ind.ventana_dias
        fin = hoy - dt.timedelta(days=max(ind.rezago, 1))
        puntos = []
        for i in range(2 * n):
            dia = fin - dt.timedelta(days=i)
            if hasta_dia is not None and dia > hasta_dia:
                continue
            puntos.append(PuntoIndicador(indicador=ind, fecha=dia, valor=actual if i < n else anterior))
        PuntoIndicador.objects.bulk_create(puntos)

    def ev(self, ind, hoy=HOY):
        return servicios.evaluar(Indicador.objects.get(pk=ind.pk), hoy)


class ColoresTests(Base):
    def test_verde_cuando_no_cambia_o_mejora(self):
        ind = self.indicador()
        self.serie(ind, 100, 100)
        e = self.ev(ind)
        self.assertEqual(e.color, VERDE)
        self.assertIn("dentro de lo esperado", e.razon)
        PuntoIndicador.objects.all().delete()
        self.serie(ind, 140, 100)
        self.assertEqual(self.ev(ind).color, VERDE)

    def test_amarillo_pasando_el_umbral_amarillo(self):
        ind = self.indicador()
        self.serie(ind, 85, 100)  # -15%
        e = self.ev(ind)
        self.assertEqual(e.color, AMARILLO)
        self.assertIn("Bajó 15%", e.razon)
        self.assertIn("umbral amarillo (10%)", e.razon)

    def test_rojo_pasando_el_umbral_rojo(self):
        ind = self.indicador()
        self.serie(ind, 60, 100)  # -40%
        e = self.ev(ind)
        self.assertEqual(e.color, ROJO)
        self.assertIn("umbral rojo (25%)", e.razon)

    def test_justo_en_el_umbral_cuenta(self):
        ind = self.indicador()
        self.serie(ind, 75, 100)  # exactamente -25%
        self.assertEqual(self.ev(ind).color, ROJO)

    def test_sentido_bajar_es_bueno(self):
        ind = self.indicador(sentido_bueno="baja", agregacion="promedio")
        self.serie(ind, 140, 100)  # sube 40%: malo
        self.assertEqual(self.ev(ind).color, ROJO)
        PuntoIndicador.objects.all().delete()
        self.serie(ind, 60, 100)  # baja 40%: bueno
        self.assertEqual(self.ev(ind).color, VERDE)

    def test_comparacion_contra_linea_base_y_contra_ambos(self):
        ind = self.indicador(comparacion="base", linea_base=2800)
        self.serie(ind, 100, 100)  # la base es por ventana completa: 28 días a 100 = 2800
        ind.save()
        self.assertEqual(self.ev(ind).color, VERDE)
        ind.linea_base = 5000  # la ventana actual (2800) está -44% bajo la base
        ind.save()
        e = self.ev(ind)
        self.assertEqual(e.color, ROJO)
        self.assertIn("línea base", e.razon)
        ind.comparacion = "anterior"
        ind.save()
        self.assertEqual(self.ev(ind).color, VERDE)  # contra el período anterior sigue estable
        ind.comparacion = "ambos"
        ind.save()
        self.assertEqual(self.ev(ind).color, ROJO)  # manda el peor

    def test_comparacion_base_sin_base_es_gris(self):
        ind = self.indicador(comparacion="base")
        self.serie(ind, 100, 100)
        e = self.ev(ind)
        self.assertEqual(e.color, GRIS)
        self.assertIn("línea base", e.razon)

    def test_la_razon_cabe_en_una_linea(self):
        ind = self.indicador()
        self.serie(ind, 60, 100)
        self.assertNotIn("\n", self.ev(ind).razon)


class GrisTests(Base):
    def test_sin_datos(self):
        e = self.ev(self.indicador())
        self.assertEqual(e.color, GRIS)
        self.assertIn("Sin datos", e.razon)

    def test_no_configurado(self):
        ind = self.indicador(configurado=False)
        self.serie(ind, 10, 100)  # aunque haya datos que parecerían una caída
        e = self.ev(ind)
        self.assertEqual(e.color, GRIS)
        self.assertIn("configurado", e.razon)

    def test_evento_clave_en_cero_por_falta_de_configuracion_es_gris_no_rojo(self):
        ind = self.indicador(nombre="Compras", fuente="ga4")
        self.serie(ind, 0, 0)
        e = self.ev(ind)
        self.assertEqual(e.color, GRIS)
        self.assertIn("no está configurada", e.razon)

    def test_caer_a_cero_desde_algo_si_es_una_caida_real(self):
        ind = self.indicador(nombre="Compras", fuente="ga4")
        self.serie(ind, 0, 50)
        self.assertEqual(self.ev(ind).color, ROJO)

    def test_periodo_anterior_en_cero_no_se_puede_comparar(self):
        ind = self.indicador()
        self.serie(ind, 50, 0)
        e = self.ev(ind)
        self.assertEqual(e.color, GRIS)
        self.assertIn("período anterior fue 0", e.razon)

    def test_datos_incompletos_no_pintan_rojo(self):
        ind = self.indicador()
        # solo 10 de 28 días en el período actual: parece una caída, pero son datos que faltan
        self.serie(ind, 100, 100, hasta_dia=HOY - dt.timedelta(days=1 + 17))
        e = self.ev(ind)
        self.assertEqual(e.color, GRIS)
        self.assertIn("Datos incompletos", e.razon)

    def test_cobertura_parcial_suficiente_no_inventa_una_caida(self):
        ind = self.indicador()
        self.serie(ind, 100, 100)
        # faltan 6 de los 28 días actuales (cobertura 79%): suma menor, valor normalizado igual
        fin = HOY - dt.timedelta(days=1)
        PuntoIndicador.objects.filter(
            indicador=ind, fecha__in=[fin - dt.timedelta(days=i) for i in range(0, 12, 2)]
        ).delete()
        e = self.ev(ind)
        self.assertEqual(e.color, VERDE)
        self.assertAlmostEqual(e.cambio_pct, 0, places=5)

    def test_volumen_chico_no_da_falsa_alarma(self):
        ind = self.indicador(volumen_minimo=100)
        self.serie(ind, 0.3, 1)  # 8 vs 28 en total: -70%, pero son 28 clics
        e = self.ev(ind)
        self.assertEqual(e.color, GRIS)
        self.assertIn("Volumen muy chico", e.razon)

    def test_sin_minimo_el_mismo_caso_si_alarma(self):
        ind = self.indicador(volumen_minimo=0)
        self.serie(ind, 0.3, 1)
        self.assertEqual(self.ev(ind).color, ROJO)

    def test_volumen_suficiente_si_se_evalua(self):
        ind = self.indicador(volumen_minimo=100)
        self.serie(ind, 60, 100)
        self.assertEqual(self.ev(ind).color, ROJO)

    def test_cuenta_de_otro_cliente_es_gris(self):
        ajena = SocialAccount.objects.create(
            workspace=self.ws_b, platform="instagram", account_platform_id="1", account_name="x"
        )
        ind = self.indicador(nombre="Alcance", fuente="red", metrica="reach")
        Indicador.objects.filter(pk=ind.pk).update(cuenta=ajena)  # esquiva clean() a propósito
        AccountInsightsSnapshot.objects.create(
            social_account=ajena, metric_key="reach", date=HOY - dt.timedelta(days=1), value=5
        )
        e = self.ev(ind)
        self.assertEqual(e.color, GRIS)
        self.assertIn("no está bien configurada", e.razon)

    def test_gris_nunca_se_convierte_en_verde_ni_rojo_por_un_experimento(self):
        ind = self.indicador()
        Experimento.objects.create(indicador=ind, titulo="Prueba", fecha_inicio=HOY - dt.timedelta(days=5))
        e = self.ev(ind)
        self.assertEqual(e.color, GRIS)
        self.assertIn("experimento activo", e.nota)


class RezagoSearchConsoleTests(Base):
    def test_search_console_trae_rezago_de_3_dias_por_defecto(self):
        ind = self.indicador(fuente="search_console")
        self.assertEqual(ind.rezago, 3)
        self.assertEqual(self.indicador(nombre="Otro", fuente="manual").rezago, 1)
        self.assertEqual(self.indicador(nombre="Otro2", fuente="search_console", rezago_dias=2).rezago, 2)

    def test_los_ultimos_dias_incompletos_no_pintan_rojo(self):
        ind = self.indicador(fuente="search_console", ventana_dias=7)
        # Datos reales hasta hoy-4; los 2 últimos días llegaron a medias (valor 1 en vez de 100).
        self.serie(ind, 100, 100)
        for d in (1, 2):
            PuntoIndicador.objects.update_or_create(
                indicador=ind, fecha=HOY - dt.timedelta(days=d), defaults={"valor": 1}
            )
        self.assertEqual(self.ev(ind).color, VERDE)
        # Contraste: sin rezago esos días incompletos sí se leen y dan una caída falsa.
        ind2 = self.indicador(nombre="Sin rezago", fuente="manual", ventana_dias=7, rezago_dias=1)
        self.serie(ind2, 100, 100)
        for d in (1, 2):
            PuntoIndicador.objects.update_or_create(
                indicador=ind2, fecha=HOY - dt.timedelta(days=d), defaults={"valor": 1}
            )
        self.assertEqual(self.ev(ind2).color, ROJO)

    def test_si_la_fuente_todavia_no_trajo_los_datos_es_gris_no_rojo(self):
        ind = self.indicador(fuente="search_console", ventana_dias=7)
        # Solo hay datos hasta hace 6 días: el período que debería estar completo no lo está.
        self.serie(ind, 100, 100, hasta_dia=HOY - dt.timedelta(days=6))
        e = self.ev(ind)
        self.assertEqual(e.color, GRIS)
        self.assertIn("Datos incompletos", e.razon)
        self.assertIn("tarda unos 3 días", e.razon)

    def test_periodos_de_igual_largo(self):
        ind = self.indicador(ventana_dias=14)
        self.serie(ind, 100, 100)
        e = self.ev(ind)
        self.assertEqual(e.valor_actual, 1400)
        self.assertEqual(e.valor_anterior, 1400)


class ExperimentoTests(Base):
    def experimento(self, ind, **kw):
        valores = {"indicador": ind, "titulo": "Nuevos títulos", "fecha_inicio": HOY - dt.timedelta(days=10)}
        valores.update(kw)
        return Experimento.objects.create(**valores)

    def test_experimento_activo_vuelve_amarillo_un_verde(self):
        ind = self.indicador()
        self.serie(ind, 100, 100)
        self.experimento(ind)
        e = self.ev(ind)
        self.assertEqual(e.color, AMARILLO)
        self.assertIn("Experimento activo", e.razon)
        self.assertIn("Nuevos títulos", e.razon)

    def test_experimento_activo_con_un_amarillo_sigue_amarillo(self):
        ind = self.indicador()
        self.serie(ind, 85, 100)
        self.experimento(ind)
        self.assertEqual(self.ev(ind).color, AMARILLO)

    def test_empate_experimento_vs_rojo_gana_el_rojo_con_nota(self):
        ind = self.indicador()
        self.serie(ind, 60, 100)  # -40%: pasa el umbral rojo
        self.experimento(ind)
        e = self.ev(ind)
        self.assertEqual(e.color, ROJO)
        self.assertEqual(e.nota, "caída durante experimento")
        self.assertIn("Caída durante experimento", e.razon)
        self.assertIn("Nuevos títulos", e.razon)

    def test_la_caida_contra_la_linea_del_experimento_tambien_gana(self):
        ind = self.indicador()
        self.serie(ind, 100, 100)  # estable contra el período anterior
        self.experimento(ind, linea_base=5000)  # pero la ventana (2800) está -44% bajo el punto de partida
        e = self.ev(ind)
        self.assertEqual(e.color, ROJO)
        self.assertEqual(e.nota, "caída durante experimento")
        self.assertIn("punto de partida del experimento", e.razon)

    def test_una_mejora_durante_el_experimento_sigue_amarilla(self):
        ind = self.indicador()
        self.serie(ind, 150, 100)
        self.experimento(ind, linea_base=2000)
        self.assertEqual(self.ev(ind).color, AMARILLO)

    def test_experimento_que_todavia_no_empieza_o_ya_cerrado_no_cuenta(self):
        ind = self.indicador()
        self.serie(ind, 100, 100)
        self.experimento(ind, fecha_inicio=HOY + dt.timedelta(days=3))
        self.assertEqual(self.ev(ind).color, VERDE)
        Experimento.objects.all().delete()
        self.experimento(ind, estado="cerrado")
        self.assertEqual(self.ev(ind).color, VERDE)

    def test_fecha_prevista_vencida_avisa_que_conviene_cerrarlo(self):
        ind = self.indicador()
        self.serie(ind, 100, 100)
        self.experimento(ind, fecha_fin_prevista=HOY - dt.timedelta(days=2))
        self.assertIn("conviene cerrarlo", self.ev(ind).razon)

    def test_linea_base_se_calcula_al_crear_si_hay_datos_previos(self):
        ind = self.indicador()
        self.serie(ind, 100, 100)  # 28 días a 100 hasta ayer
        exp = self.experimento(ind, fecha_inicio=HOY)
        self.assertEqual(exp.linea_base, 2800)
        sin_datos = self.indicador(nombre="Sin datos")
        self.assertIsNone(self.experimento(sin_datos).linea_base)

    def test_cerrar_muestra_el_resultado_contra_la_linea_base(self):
        casos = [(130, "mejoro", "mejoró"), (60, "empeoro", "empeoró"), (102, "sin_cambio", "no cambió de forma clara")]
        for i, (valor, esperado, verbo) in enumerate(casos):
            ind = self.indicador(nombre=f"Ind {i}")
            self.serie(ind, valor, 100)
            exp = self.experimento(ind, linea_base=2800, fecha_inicio=HOY - dt.timedelta(days=40))
            servicios.cerrar_experimento(exp, HOY)
            exp.refresh_from_db()
            self.assertEqual((exp.estado, exp.resultado), ("cerrado", esperado), valor)
            self.assertEqual(exp.fecha_cierre, HOY)
            texto = servicios.texto_resultado(exp)
            self.assertIn(verbo, texto)
            self.assertIn("línea base", texto)
            self.assertNotIn("Ojo", texto)  # duró más que la ventana

    def test_resultado_respeta_el_sentido_del_indicador(self):
        ind = self.indicador(sentido_bueno="baja", agregacion="promedio")
        self.serie(ind, 60, 100)
        exp = self.experimento(ind, linea_base=100, fecha_inicio=HOY - dt.timedelta(days=40))
        servicios.cerrar_experimento(exp, HOY)
        self.assertEqual(exp.resultado, "mejoro")  # bajar era lo bueno

    def test_cerrar_sin_datos_o_sin_base_no_inventa_un_resultado(self):
        ind = self.indicador()
        exp = self.experimento(ind, linea_base=2800)
        servicios.cerrar_experimento(exp, HOY)
        self.assertEqual(exp.resultado, "sin_datos")
        self.assertIn("sin datos suficientes", servicios.texto_resultado(exp))

    def test_experimento_corto_avisa_que_mezcla_dias_previos(self):
        ind = self.indicador()
        self.serie(ind, 130, 100)
        exp = self.experimento(ind, linea_base=2800, fecha_inicio=HOY - dt.timedelta(days=5))
        servicios.cerrar_experimento(exp, HOY)
        self.assertIn("mezcla días anteriores", servicios.texto_resultado(exp))

    def test_al_cerrar_el_indicador_vuelve_a_su_color_y_muestra_el_resultado(self):
        ind = self.indicador()
        self.serie(ind, 100, 100)
        exp = self.experimento(ind, linea_base=2000, fecha_inicio=HOY - dt.timedelta(days=40))
        self.assertEqual(self.ev(ind).color, AMARILLO)
        servicios.cerrar_experimento(exp, HOY)
        filas = servicios.evaluar_workspace(self.ws, HOY)
        self.assertEqual(filas[0].color, VERDE)
        self.assertEqual(filas[0].experimento_cerrado.resultado, "mejoro")


class OrdenTests(Base):
    def test_rojos_primero_y_gris_antes_que_verde(self):
        for nombre, actual in (("Verde", 100), ("Amarillo", 85), ("Rojo", 60)):
            ind = self.indicador(nombre=nombre)
            self.serie(ind, actual, 100)
        self.indicador(nombre="Gris")
        colores = [e.color for e in servicios.evaluar_workspace(self.ws, HOY)]
        self.assertEqual(colores, [ROJO, AMARILLO, GRIS, VERDE])

    def test_dentro_del_color_el_que_mas_cayo_va_primero(self):
        for nombre, actual in (("Poco", 70), ("Mucho", 40)):
            self.serie(self.indicador(nombre=nombre), actual, 100)
        self.assertEqual([e.indicador.nombre for e in servicios.evaluar_workspace(self.ws, HOY)], ["Mucho", "Poco"])


class FuenteRedTests(Base):
    def test_lee_las_metricas_de_la_cuenta_conectada(self):
        cuenta = SocialAccount.objects.create(
            workspace=self.ws, platform="instagram", account_platform_id="9", account_name="IG"
        )
        ind = self.indicador(nombre="Alcance", fuente="red", metrica="reach", cuenta=cuenta)
        fin = HOY - dt.timedelta(days=1)
        AccountInsightsSnapshot.objects.bulk_create(
            [
                AccountInsightsSnapshot(
                    social_account=cuenta,
                    metric_key="reach",
                    date=fin - dt.timedelta(days=i),
                    value=60 if i < 28 else 100,
                )
                for i in range(56)
            ]
        )
        self.assertEqual(self.ev(ind).color, ROJO)

    def test_no_se_puede_configurar_con_una_cuenta_de_otro_cliente(self):
        ajena = SocialAccount.objects.create(
            workspace=self.ws_b, platform="instagram", account_platform_id="1", account_name="x"
        )
        with self.assertRaises(ValidationError):
            Indicador(workspace=self.ws, nombre="X", fuente="red", metrica="reach", cuenta=ajena).full_clean()


class AislamientoTests(Base):
    def test_cada_cliente_ve_solo_lo_suyo(self):
        a = self.indicador(self.ws, "Solo de A")
        b = self.indicador(self.ws_b, "Solo de B")
        self.serie(a, 60, 100)
        self.serie(b, 100, 100)
        self.assertEqual([e.indicador.nombre for e in servicios.evaluar_workspace(self.ws, HOY)], ["Solo de A"])
        self.assertEqual([e.indicador.nombre for e in servicios.evaluar_workspace(self.ws_b, HOY)], ["Solo de B"])

    def test_mismo_nombre_en_dos_clientes_no_se_mezcla(self):
        a = self.indicador(self.ws, "Clics")
        b = self.indicador(self.ws_b, "Clics")
        self.serie(a, 60, 100)
        self.serie(b, 100, 100)
        self.assertEqual(self.ev(a).color, ROJO)
        self.assertEqual(self.ev(b).color, VERDE)

    def test_un_experimento_de_un_cliente_no_afecta_a_otro(self):
        a = self.indicador(self.ws, "Clics")
        b = self.indicador(self.ws_b, "Clics")
        self.serie(a, 100, 100)
        self.serie(b, 100, 100)
        Experimento.objects.create(indicador=a, titulo="Solo A", fecha_inicio=HOY - dt.timedelta(days=3))
        self.assertEqual(self.ev(a).color, AMARILLO)
        self.assertEqual(self.ev(b).color, VERDE)

    def test_el_miembro_de_un_cliente_no_abre_el_semaforo_de_otro(self):
        self.indicador(self.ws_b, "Secreto de B")
        navegador = Client()
        navegador.force_login(self.owner)  # miembro de A, no de B
        self.assertEqual(navegador.get(f"/workspace/{self.ws.id}/semaforo/").status_code, 200)
        self.assertEqual(navegador.get(f"/workspace/{self.ws_b.id}/semaforo/").status_code, 403)

    def test_la_vista_rechaza_a_un_miembro_con_rol_de_cliente_aunque_el_middleware_no_lo_frene(self):
        from django.core.exceptions import PermissionDenied
        from django.test import RequestFactory

        from apps.indicadores import views

        peticion = RequestFactory().get("/")
        peticion.user = self.cliente
        with self.assertRaises(PermissionDenied):
            views.semaforo_workspace(peticion, self.ws.id)
        peticion.user = self.owner
        self.assertEqual(views.semaforo_workspace(peticion, self.ws.id).status_code, 200)

    def test_la_vista_de_todos_los_clientes_solo_lista_los_del_usuario(self):
        self.indicador(self.ws, "Clics")
        navegador = Client()
        navegador.force_login(self.owner)
        r = navegador.get("/semaforo/")
        self.assertContains(r, "Cliente A")
        self.assertNotContains(r, "Cliente B")

    def test_el_cliente_no_abre_el_semaforo_interno_ni_anonimos(self):
        navegador = Client()
        navegador.force_login(self.cliente)
        r = navegador.get(f"/workspace/{self.ws.id}/semaforo/")
        self.assertIn(r.status_code, (302, 403))  # the existing portal rules may redirect first
        self.assertNotEqual(r.status_code, 200)
        self.assertEqual(Client().get(f"/workspace/{self.ws.id}/semaforo/").status_code, 302)

    def test_el_portal_del_cliente_solo_muestra_sus_indicadores(self):
        self.indicador(self.ws, "Visitas de A")
        self.indicador(self.ws_b, "Visitas de B")
        cuerpo = self.portal().get("/portal/reports/").content.decode()
        self.assertIn("Visitas de A", cuerpo)
        self.assertNotIn("Visitas de B", cuerpo)

    def portal(self):
        token = MagicLinkToken.objects.create(user=self.cliente, workspace=self.ws)
        navegador = Client()
        navegador.post(f"/portal/{token.token}/")
        return navegador


class VistaInternaTests(Base):
    def test_ordena_por_urgencia_y_muestra_valor_cambio_color_y_razon(self):
        hoy = servicios.hoy_del_cliente(self.ws)
        ok = self.indicador(nombre="Estable")
        mal = self.indicador(nombre="Cayendo")
        self.serie(ok, 100, 100, hoy=hoy)
        self.serie(mal, 60, 100, hoy=hoy)
        navegador = Client()
        navegador.force_login(self.owner)
        cuerpo = navegador.get(f"/workspace/{self.ws.id}/semaforo/").content.decode()
        self.assertLess(cuerpo.index("Cayendo"), cuerpo.index("Estable"))
        self.assertIn("Rojo", cuerpo)
        self.assertIn("-40%", cuerpo)
        self.assertIn("Bajó 40%", cuerpo)


class VistaClienteTests(Base):
    def portal(self):
        token = MagicLinkToken.objects.create(user=self.cliente, workspace=self.ws)
        navegador = Client()
        navegador.post(f"/portal/{token.token}/")
        return navegador

    def caida(self, **kw):
        hoy = servicios.hoy_del_cliente(self.ws)
        ind = self.indicador(nombre="Visitas", **kw)
        self.serie(ind, 60, 100, hoy=hoy)
        return ind

    def test_por_defecto_no_hay_colores_ni_razones_ni_lenguaje_alarmante(self):
        self.caida()
        cuerpo = self.portal().get("/portal/reports/").content.decode()
        self.assertIn("Visitas", cuerpo)
        self.assertIn("Estamos trabajando en este punto", cuerpo)
        for prohibida in ("sem-badge", "sem-rojo", "sem-amarillo", "umbral", "Rojo", "caída", "Caída", "Bajó"):
            self.assertNotIn(prohibida, cuerpo)

    def test_con_el_interruptor_prendido_el_cliente_ve_el_semaforo_completo(self):
        self.caida()
        call_command("semaforo_cliente", "--espacio", "Cliente A", "--mostrar", "si", stdout=StringIO())
        cuerpo = self.portal().get("/portal/reports/").content.decode()
        self.assertIn("sem-rojo", cuerpo)
        self.assertIn("umbral rojo", cuerpo)

    def test_interruptor_apagado_por_defecto(self):
        self.assertFalse(ConfigSemaforo.objects.filter(semaforo_completo_al_cliente=True).exists())
        salida = StringIO()
        call_command("semaforo_cliente", "--espacio", "Cliente A", stdout=salida)
        self.assertIn("solo tendencias", salida.getvalue())

    def test_experimento_activo_se_cuenta_en_positivo_y_sin_la_descripcion_interna(self):
        ind = self.caida()
        Experimento.objects.create(
            indicador=ind,
            titulo="Nuevos títulos",
            descripcion="NOTA INTERNA: el cliente anterior se quejó",
            fecha_inicio=dt.date.today(),
        )
        cuerpo = self.portal().get("/portal/reports/").content.decode()
        self.assertIn("Estamos probando un cambio: Nuevos títulos", cuerpo)
        self.assertNotIn("NOTA INTERNA", cuerpo)
        self.assertNotIn("sem-badge", cuerpo)

    def test_resultado_de_un_experimento_cerrado_en_lenguaje_neutro(self):
        hoy = servicios.hoy_del_cliente(self.ws)
        ind = self.indicador(nombre="Visitas")
        self.serie(ind, 60, 100, hoy=hoy)
        exp = Experimento.objects.create(
            indicador=ind, titulo="Prueba A", fecha_inicio=hoy - dt.timedelta(days=60), linea_base=2800
        )
        servicios.cerrar_experimento(exp, hoy)
        cuerpo = self.portal().get("/portal/reports/").content.decode()
        self.assertIn("Resultado de «Prueba A»", cuerpo)
        self.assertIn("aprendimos", cuerpo)
        self.assertNotIn("empeoró", cuerpo)

    def test_indicador_oculto_al_cliente_no_aparece(self):
        self.caida(visible_cliente=False)
        cuerpo = self.portal().get("/portal/reports/").content.decode()
        self.assertNotIn("Visitas", cuerpo)
        self.assertIn("Pronto vas a ver tus reportes", cuerpo)

    def test_gris_se_muestra_como_reuniendo_datos(self):
        self.indicador(nombre="Compras")
        cuerpo = self.portal().get("/portal/reports/").content.decode()
        self.assertIn("Estamos reuniendo datos", cuerpo)
        self.assertNotIn("sem-badge", cuerpo)


class ComandosTests(Base):
    def correr(self, comando, *args):
        salida = StringIO()
        call_command(comando, *args, stdout=salida)
        return salida.getvalue()

    def test_configurar_crea_y_actualiza_sin_tocar_codigo(self):
        self.correr(
            "configurar_indicador",
            "--espacio",
            "Cliente A",
            "--nombre",
            "Clics",
            "--fuente",
            "search_console",
            "--metrica",
            "clicks",
            "--amarillo",
            "8",
            "--rojo",
            "20",
            "--base",
            "4200",
            "--volumen-minimo",
            "50",
        )
        ind = Indicador.objects.get(workspace=self.ws, nombre="Clics")
        self.assertEqual(
            (ind.umbral_amarillo, ind.umbral_rojo, ind.linea_base, ind.volumen_minimo, ind.rezago), (8, 20, 4200, 50, 3)
        )
        self.correr("configurar_indicador", "--espacio", "Cliente A", "--nombre", "clics", "--rojo", "30")
        ind.refresh_from_db()
        self.assertEqual((ind.umbral_rojo, ind.umbral_amarillo), (30, 8))  # solo cambió lo indicado
        self.assertEqual(Indicador.objects.filter(workspace=self.ws).count(), 1)

    def test_configurar_rechaza_umbrales_invertidos_y_cuentas_ajenas(self):
        with self.assertRaises(CommandError):
            self.correr(
                "configurar_indicador", "--espacio", "Cliente A", "--nombre", "X", "--amarillo", "30", "--rojo", "10"
            )
        ajena = SocialAccount.objects.create(
            workspace=self.ws_b, platform="instagram", account_platform_id="1", account_name="x"
        )
        with self.assertRaises(CommandError):
            self.correr(
                "configurar_indicador",
                "--espacio",
                "Cliente A",
                "--nombre",
                "R",
                "--fuente",
                "red",
                "--metrica",
                "reach",
                "--cuenta",
                str(ajena.id),
            )

    def test_cargar_valores_por_fecha_y_por_csv(self):
        ind = self.indicador()
        self.correr(
            "cargar_indicador", "--espacio", "Cliente A", "--nombre", "Clics", "--fecha", "2026-11-01", "--valor", "10"
        )
        self.correr(
            "cargar_indicador", "--espacio", "Cliente A", "--nombre", "Clics", "--fecha", "2026-11-01", "--valor", "12"
        )
        self.assertEqual(PuntoIndicador.objects.get(indicador=ind).valor, 12)  # recargar reemplaza
        import os
        import tempfile

        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False) as f:
            f.write("fecha,valor\n2026-11-02,5\n2026-11-03,7.5\n")
            ruta = f.name
        try:
            self.correr("cargar_indicador", "--espacio", "Cliente A", "--nombre", "Clics", "--archivo", ruta)
        finally:
            os.unlink(ruta)
        self.assertEqual(PuntoIndicador.objects.filter(indicador=ind).count(), 3)

    def test_no_se_carga_a_mano_un_indicador_de_red(self):
        cuenta = SocialAccount.objects.create(
            workspace=self.ws, platform="instagram", account_platform_id="9", account_name="IG"
        )
        self.indicador(nombre="Alcance", fuente="red", metrica="reach", cuenta=cuenta)
        with self.assertRaises(CommandError):
            self.correr(
                "cargar_indicador",
                "--espacio",
                "Cliente A",
                "--nombre",
                "Alcance",
                "--fecha",
                "2026-11-01",
                "--valor",
                "1",
            )

    def test_experimento_se_crea_lista_y_cierra(self):
        ind = self.indicador()
        hoy = servicios.hoy_del_cliente(self.ws)
        self.serie(ind, 100, 100, hoy=hoy)
        salida = self.correr(
            "experimento_semaforo",
            "--espacio",
            "Cliente A",
            "--indicador",
            "Clics",
            "--titulo",
            "Prueba",
            "--inicio",
            hoy.isoformat(),
        )
        self.assertIn("línea base", salida)
        exp = Experimento.objects.get()
        self.assertIn("Prueba", self.correr("experimento_semaforo", "--espacio", "Cliente A", "--listar"))
        cierre = self.correr("experimento_semaforo", "--espacio", "Cliente A", "--cerrar", str(exp.id))
        self.assertIn("cerrado", cierre)
        with self.assertRaises(CommandError):
            self.correr("experimento_semaforo", "--espacio", "Cliente A", "--cerrar", str(exp.id))

    def test_no_se_cierra_el_experimento_de_otro_cliente(self):
        ind_b = self.indicador(self.ws_b, "Clics")
        exp = Experimento.objects.create(indicador=ind_b, titulo="De B", fecha_inicio=dt.date.today())
        with self.assertRaises(CommandError):
            self.correr("experimento_semaforo", "--espacio", "Cliente A", "--cerrar", str(exp.id))
        exp.refresh_from_db()
        self.assertEqual(exp.estado, "activo")

    def test_ver_semaforo_muestra_color_y_razon(self):
        ind = self.indicador()
        hoy = servicios.hoy_del_cliente(self.ws)
        self.serie(ind, 60, 100, hoy=hoy)
        salida = self.correr("ver_semaforo", "--espacio", "Cliente A")
        self.assertIn("ROJO", salida)
        self.assertIn("umbral rojo", salida)
