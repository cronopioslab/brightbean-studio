"""Tests del conector de métricas (GA4 y Search Console vía Composio).

Composio SIEMPRE está simulado: ``FakeGoogle`` reemplaza al lector y registra cada
llamada. Nada de esto puede tocar Google ni Composio."""

import datetime as dt
from io import StringIO
from unittest import mock

from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from apps.accounts.models import User
from apps.client_portal.models import MagicLinkToken
from apps.indicadores import conector, resumen, servicios
from apps.indicadores.conector import (
    GA4,
    GSC,
    TOOL_GA4,
    TOOL_GSC,
    LectorComposio,
    LectorError,
    Medido,
    guardar_registros,
    rango_a_traer,
    traer_fuente,
)
from apps.indicadores.models import ConexionMetricas, Indicador, MetricaDiaria, PuntoIndicador
from apps.members.models import OrgMembership, WorkspaceMembership
from apps.organizations.models import Organization
from apps.workspaces.models import Workspace

HOY = dt.date(2026, 11, 29)
CMD = "apps.indicadores.management.commands.traer_metricas.LectorComposio"


def d8(dia):
    return dia.strftime("%Y%m%d")


def ga4_resp(dims, mets, filas):
    return {
        "dimensionHeaders": [{"name": d} for d in dims],
        "metricHeaders": [{"name": m, "type": "TYPE_INTEGER"} for m in mets],
        "rows": [
            {
                "dimensionValues": [{"value": str(v)} for v in f[: len(dims)]],
                "metricValues": [{"value": str(v)} for v in f[len(dims) :]],
            }
            for f in filas
        ],
        "rowCount": len(filas),
    }


GA4_COLUMNAS = {  # métricas de cada tabla, en el orden en que las traen las filas de prueba
    ("date",): ["sessions", "totalUsers", "engagedSessions", "keyEvents"],
    ("date", "sessionDefaultChannelGroup"): ["sessions"],
    ("eventName",): ["eventCount"],
    ("date", "eventName"): ["eventCount"],
}


def solo_keyevents(excepcion):
    """Hace fallar únicamente la consulta que pide la métrica keyEvents."""
    return lambda slug, args: (
        excepcion if (slug == TOOL_GA4 and [m["name"] for m in args["metrics"]] == ["keyEvents"]) else None
    )


class FakeGoogle:
    """Responde como GA4 y Search Console: pagina, filtra eventos y a veces no trae ``rows``."""

    def __init__(self):
        self.ga4 = {}  # dimensiones -> filas (dimensiones + métricas, en el orden pedido)
        self.gsc = {}  # dimensiones -> filas {"keys": [...], "clicks": ..}
        self.gsc_meta = None
        self.llamadas = []
        self.error = None
        self.error_tras = None  # (n, excepción): falla a partir de la llamada n
        self.falla_si = None  # función (slug, args) -> excepción | None: falla solo ciertas consultas

    def ejecutar(self, slug, argumentos, *, user_id, cuenta_id, version):
        self.llamadas.append(
            {"slug": slug, "args": argumentos, "user_id": user_id, "cuenta_id": cuenta_id, "version": version}
        )
        if self.error:
            raise self.error
        if self.error_tras and len(self.llamadas) > self.error_tras[0]:
            raise self.error_tras[1]
        if self.falla_si and (excepcion := self.falla_si(slug, argumentos)):
            raise excepcion
        if slug == TOOL_GA4:
            dims = tuple(d["name"] for d in argumentos["dimensions"])
            filas = list(self.ga4.get(dims, []))
            if "date" in dims:  # como GA4: solo las fechas del rango pedido
                rango = argumentos["dateRanges"][0]
                ini, fin = rango["startDate"].replace("-", ""), rango["endDate"].replace("-", "")
                filas = [f for f in filas if ini <= f[dims.index("date")] <= fin]
            filtro = argumentos.get("dimensionFilter")
            if filtro:
                valores = set(filtro["filter"]["inListFilter"]["values"])
                filas = [f for f in filas if f[dims.index("eventName")] in valores]
            pagina = filas[argumentos["offset"] : argumentos["offset"] + argumentos["limit"]]
            if not pagina:
                return {"rowCount": 0}  # sin la clave «rows»: sin datos
            pedidas = [m["name"] for m in argumentos["metrics"]]
            columnas = GA4_COLUMNAS[dims]
            pagina = [  # solo las métricas pedidas, como GA4 (None si la fila de prueba no la trae)
                f[: len(dims)]
                + tuple(
                    f[len(dims) + columnas.index(m)] if len(f) > len(dims) + columnas.index(m) else None
                    for m in pedidas
                )
                for f in pagina
            ]
            return ga4_resp(dims, pedidas, pagina) | {"rowCount": len(filas)}
        assert slug == TOOL_GSC
        filas = list(self.gsc.get(tuple(argumentos["dimensions"]), []))
        if "date" in argumentos["dimensions"]:  # como Search Console: solo el rango pedido
            filas = [f for f in filas if argumentos["start_date"] <= f["keys"][0] <= argumentos["end_date"]]
        pagina = filas[argumentos["start_row"] : argumentos["start_row"] + argumentos["row_limit"]]
        data = {"metadata": self.gsc_meta} if self.gsc_meta else {}
        if pagina:
            data["rows"] = pagina
        return data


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
        self.con = self.conexion(self.ws, "123456789", "sc-domain:cliente-a.test", ["lead", "compra"], "a")
        self.google = FakeGoogle()

    def conexion(self, ws, propiedad, sitio, eventos, sufijo, **kw):
        return ConexionMetricas.objects.create(
            workspace=ws,
            activo=True,
            composio_user_id=f"cronopios-{sufijo}",
            ga4_cuenta_id=f"ca_ga_{sufijo}",
            gsc_cuenta_id=f"ca_gsc_{sufijo}",
            ga4_propiedad=propiedad,
            gsc_sitio=sitio,
            eventos_clave=eventos,
            **kw,
        )

    # -- datos de prueba -----------------------------------------------------

    def dias(self, fuente, hoy=HOY, n=7):
        fin = conector.fin_de_fuente(self.con, fuente, hoy)
        return [fin - dt.timedelta(days=i) for i in range(n - 1, -1, -1)]

    def cargar_ga4(self, dias, sesiones=100, usuarios=80, enganchadas=60, leads=None, canales=None, clave_total=4):
        self.google.ga4[("date",)] = [(d8(d), sesiones, usuarios, enganchadas, clave_total) for d in dias]
        self.google.ga4[("date", "sessionDefaultChannelGroup")] = [
            (d8(d), canal, v) for d in dias for canal, v in (canales or {"Organic Search": 70, "Direct": 30}).items()
        ]
        self.google.ga4[("eventName",)] = [("lead", 9)] if leads is not None else []
        self.google.ga4[("date", "eventName")] = (
            [(d8(d), "lead", leads) for d in dias if leads] if leads is not None else []
        )

    def cargar_gsc(self, dias, clics=10, impresiones=100, posicion=5.0, paginas=None):
        self.google.gsc[("date",)] = [
            {"keys": [d.isoformat()], "clicks": clics, "impressions": impresiones, "ctr": 0.99, "position": posicion}
            for d in dias
        ]
        self.google.gsc[("date", "page")] = [
            {"keys": [d.isoformat(), url], "clicks": c, "impressions": 50, "ctr": 0.2, "position": 3.0}
            for d in dias
            for url, c in (paginas or {"https://cliente-a.test/blog": 6, "https://cliente-a.test/": 4}).items()
        ]

    def traer(self, fuente, hoy=HOY, **kw):
        kw.setdefault("relleno", False)
        return traer_fuente(Medido(self.google, 1000), ConexionMetricas.objects.get(pk=self.con.pk), fuente, hoy, **kw)

    def valores(self, fuente, metrica, dimension="", ws=None):
        return {
            m.fecha: m.valor
            for m in MetricaDiaria.objects.filter(
                workspace=ws or self.ws, fuente=fuente, metrica=metrica, dimension=dimension
            )
        }


class GA4Tests(Base):
    def test_guarda_sesiones_usuarios_y_tasa_de_interaccion(self):
        dias = self.dias(GA4)
        self.cargar_ga4(dias, sesiones=100, usuarios=80, enganchadas=60)
        res = self.traer(GA4)
        self.assertEqual(res.error, "")
        self.assertEqual(set(self.valores(GA4, "sessions").values()), {100})
        self.assertEqual(set(self.valores(GA4, "users").values()), {80})
        self.assertEqual(
            set(self.valores(GA4, "engagement_rate").values()), {0.6}
        )  # recalculada: enganchadas / sesiones
        self.assertEqual(set(self.valores(GA4, "channel_sessions", "Organic Search").values()), {70})

    def test_guarda_keyevents_total_y_eventcount_por_evento_por_separado(self):
        dias = self.dias(GA4)
        self.cargar_ga4(dias, leads=3, clave_total=11)  # keyEvents total 11; el evento «lead» cuenta 3
        self.traer(GA4)
        self.assertEqual(set(self.valores(GA4, "key_events").values()), {11})
        self.assertEqual(set(self.valores(GA4, "key_event", "lead").values()), {3})
        nombres = lambda c: [d["name"] for d in c["args"]["dimensions"]]  # noqa: E731
        key_events = next(
            c["args"] for c in self.google.llamadas if [m["name"] for m in c["args"]["metrics"]] == ["keyEvents"]
        )
        self.assertEqual([d["name"] for d in key_events["dimensions"]], ["date"])
        por_evento = next(c["args"] for c in self.google.llamadas if nombres(c) == ["date", "eventName"])
        self.assertEqual(
            [m["name"] for m in por_evento["metrics"]], ["eventCount"]
        )  # por evento sigue siendo eventCount

    def test_keyevents_en_cero_es_un_cero_medido_y_si_no_viene_es_sin_dato(self):
        dias = self.dias(GA4)
        self.cargar_ga4(dias, clave_total=0)
        self.traer(GA4)
        self.assertEqual(set(self.valores(GA4, "key_events").values()), {0})  # GA4 midió 0 eventos clave
        MetricaDiaria.objects.filter(workspace=self.ws, metrica="key_events").delete()
        self.google.ga4[("date",)] = [(d8(d), 100, 80, 60) for d in dias]  # la respuesta ya no trae keyEvents
        self.traer(GA4)
        guardados = MetricaDiaria.objects.filter(workspace=self.ws, metrica="key_events")
        self.assertEqual(set(guardados.values_list("valor", flat=True)), {None})
        self.assertFalse(guardados.filter(valor=0).exists())

    def test_las_llamadas_usan_la_propiedad_la_cuenta_y_la_version_fijada(self):
        self.cargar_ga4(self.dias(GA4), leads=5)
        self.traer(GA4)
        for llamada in self.google.llamadas:
            self.assertEqual(llamada["slug"], TOOL_GA4)
            self.assertEqual(llamada["args"]["property"], "properties/123456789")
            self.assertEqual((llamada["user_id"], llamada["cuenta_id"]), ("cronopios-a", "ca_ga_a"))
            self.assertEqual(llamada["version"], "20261116_00")
        filtradas = [c for c in self.google.llamadas if "dimensionFilter" in c["args"]]
        self.assertTrue(filtradas)
        for c in filtradas:
            self.assertEqual(c["args"]["dimensionFilter"]["filter"]["inListFilter"]["values"], ["lead", "compra"])

    def test_evento_que_no_existe_en_ga4_es_null_no_cero(self):
        dias = self.dias(GA4)
        self.cargar_ga4(dias, leads=3)  # «lead» existe; «compra» no aparece nunca
        self.traer(GA4)
        compra = MetricaDiaria.objects.filter(workspace=self.ws, metrica="key_event", dimension="compra")
        self.assertEqual(compra.count(), len(dias))
        self.assertEqual(set(compra.values_list("valor", flat=True)), {None})
        self.assertFalse(compra.filter(valor=0).exists())
        self.assertEqual(set(self.valores(GA4, "key_event", "lead").values()), {3})

    def test_evento_que_existe_y_no_se_disparo_un_dia_con_trafico_es_cero_real(self):
        dias = self.dias(GA4)
        self.cargar_ga4(dias, leads=3)
        self.google.ga4[("date", "eventName")] = [(d8(d), "lead", 3) for d in dias[:-1]]  # el último día no hubo leads
        self.traer(GA4)
        self.assertEqual(self.valores(GA4, "key_event", "lead")[dias[-1]], 0.0)

    def test_dia_sin_ningun_dato_de_ga4_no_se_inventa_como_cero(self):
        dias = self.dias(GA4)
        self.cargar_ga4(dias[:-2], leads=3)  # GA4 no devolvió nada para los 2 últimos días
        self.traer(GA4)
        ultimo = dias[-1]
        self.assertNotIn(ultimo, self.valores(GA4, "sessions"))  # ni siquiera 0
        self.assertIsNone(self.valores(GA4, "key_event", "lead")[ultimo])  # y el evento, sin dato

    def test_respuesta_sin_rows_es_sin_datos_y_no_escribe_ceros(self):
        res = self.traer(GA4)  # el Google falso no tiene nada: responde sin «rows»
        self.assertEqual(res.error, "")
        self.assertFalse(MetricaDiaria.objects.filter(workspace=self.ws, valor=0).exists())
        self.assertFalse(MetricaDiaria.objects.filter(workspace=self.ws, metrica="sessions").exists())

    def test_una_respuesta_vacia_no_pisa_valores_reales(self):
        dias = self.dias(GA4)
        self.cargar_ga4(dias)
        self.traer(GA4)
        antes = self.valores(GA4, "sessions")
        self.google.ga4 = {}  # la API responde vacío por un problema raro
        self.traer(GA4)
        self.assertEqual(self.valores(GA4, "sessions"), antes)

    def test_idempotente_releer_un_dia_reemplaza_su_valor_sin_duplicar(self):
        dias = self.dias(GA4)
        self.cargar_ga4(dias, sesiones=100, leads=2)
        self.traer(GA4)
        cantidad = MetricaDiaria.objects.filter(workspace=self.ws).count()
        self.traer(GA4)
        self.assertEqual(MetricaDiaria.objects.filter(workspace=self.ws).count(), cantidad)
        # GA4 completa los datos del último día más tarde: la lectura siguiente lo reemplaza
        self.google.ga4[("date",)][-1] = (d8(dias[-1]), 140, 80, 60, 4)
        self.traer(GA4)
        self.assertEqual(MetricaDiaria.objects.filter(workspace=self.ws).count(), cantidad)
        self.assertEqual(self.valores(GA4, "sessions")[dias[-1]], 140)

    def test_pagina_con_offset_y_limit(self):
        dias = self.dias(GA4, n=5)
        self.cargar_ga4(dias)
        with mock.patch.object(conector, "GA4_PAGINA", 2):
            self.traer(GA4, dias=5)
        pedidas = [
            c["args"]["offset"]
            for c in self.google.llamadas
            if [d["name"] for d in c["args"]["dimensions"]] == ["date"]
            and "sessions" in [m["name"] for m in c["args"]["metrics"]]
        ]
        pedidas_key_events = [
            c["args"]["offset"]
            for c in self.google.llamadas
            if [m["name"] for m in c["args"]["metrics"]] == ["keyEvents"]
        ]
        self.assertEqual(pedidas_key_events, [0, 2, 4])  # la consulta aislada también pagina
        self.assertEqual(pedidas, [0, 2, 4])
        self.assertEqual(len(self.valores(GA4, "sessions")), 5)  # no se pierde ninguna fila

    def test_filas_sin_encabezados_se_rechazan(self):
        self.google.ga4[("date",)] = [(d8(self.dias(GA4)[-1]), 1, 1, 1, 1)]
        original = self.google.ejecutar

        def sin_encabezados(slug, argumentos, **kw):
            data = original(slug, argumentos, **kw)
            data.pop("dimensionHeaders", None)
            data.pop("metricHeaders", None)
            return data

        self.google.ejecutar = sin_encabezados
        res = self.traer(GA4)
        self.assertIn("sin encabezados", res.error)


class KeyEventsAisladosTests(Base):
    """keyEvents va en su propia consulta: si falla, lo demás se guarda y solo las conversiones quedan sin dato."""

    def metricas_pedidas(self):
        return [[m["name"] for m in c["args"]["metrics"]] for c in self.google.llamadas]

    def test_keyevents_se_pide_solo_y_ninguna_otra_consulta_lo_incluye(self):
        self.cargar_ga4(self.dias(GA4), leads=3)
        self.traer(GA4)
        pedidas = self.metricas_pedidas()
        self.assertEqual(sum(1 for m in pedidas if "keyEvents" in m), 1)
        self.assertIn(["keyEvents"], pedidas)
        self.assertIn(["sessions", "totalUsers", "engagedSessions"], pedidas)
        self.assertEqual(pedidas[-1], ["keyEvents"])  # la última: lo anterior ya está leído si falla

    def test_si_keyevents_falla_sesiones_y_usuarios_se_guardan(self):
        dias = self.dias(GA4)
        self.cargar_ga4(dias, sesiones=100, usuarios=80, enganchadas=60, leads=3)
        self.google.falla_si = solo_keyevents(LectorError("400 INVALID_ARGUMENT: metric keyEvents"))
        res = self.traer(GA4)
        self.assertEqual(res.error, "")  # no es un error de la lectura: lo demás salió bien
        self.assertEqual(len(res.avisos), 1)
        self.assertIn("conversiones", res.avisos[0])
        self.assertEqual(set(self.valores(GA4, "sessions").values()), {100})
        self.assertEqual(set(self.valores(GA4, "users").values()), {80})
        self.assertEqual(set(self.valores(GA4, "engagement_rate").values()), {0.6})
        self.assertEqual(set(self.valores(GA4, "channel_sessions", "Organic Search").values()), {70})
        self.assertEqual(
            set(self.valores(GA4, "key_event", "lead").values()), {3}
        )  # el conteo por evento tampoco se pierde

    def test_las_conversiones_totales_quedan_sin_dato_no_en_cero(self):
        dias = self.dias(GA4)
        self.cargar_ga4(dias)
        self.google.falla_si = solo_keyevents(LectorError("503 backend error"))
        self.traer(GA4)
        conversiones = MetricaDiaria.objects.filter(workspace=self.ws, metrica="key_events")
        self.assertEqual(conversiones.count(), len(dias))
        self.assertEqual(set(conversiones.values_list("valor", flat=True)), {None})
        self.assertFalse(conversiones.filter(valor=0).exists())

    def test_el_semaforo_deja_gris_las_conversiones_y_sigue_con_lo_demas(self):
        sesiones = Indicador.objects.create(workspace=self.ws, nombre="Sesiones", fuente="ga4", metrica="sessions")
        conversiones = Indicador.objects.create(
            workspace=self.ws, nombre="Conversiones", fuente="ga4", metrica="key_events"
        )
        fin = conector.fin_de_fuente(self.con, GA4, HOY)
        dias = [fin - dt.timedelta(days=i) for i in range(56)]
        self.google.ga4[("date",)] = [(d8(d), 100, 80, 60, 5) for d in dias]
        self.google.falla_si = solo_keyevents(LectorError("500 internal"))
        self.traer(GA4, dias=56)
        self.assertEqual(PuntoIndicador.objects.filter(indicador=sesiones).count(), 56)
        self.assertFalse(PuntoIndicador.objects.filter(indicador=conversiones).exists())
        por_nombre = {e.indicador.nombre: e for e in servicios.evaluar_workspace(self.ws, HOY)}
        self.assertEqual(por_nombre["Sesiones"].color, servicios.VERDE)
        self.assertEqual(por_nombre["Conversiones"].color, servicios.GRIS)  # nunca rojo, nunca 0
        self.assertIn("Sin datos", por_nombre["Conversiones"].razon)

    def test_con_conversiones_previas_una_falla_no_las_pisa_ni_las_vuelve_rojas(self):
        ind = Indicador.objects.create(workspace=self.ws, nombre="Conversiones", fuente="ga4", metrica="key_events")
        fin = conector.fin_de_fuente(self.con, GA4, HOY)
        self.google.ga4[("date",)] = [(d8(fin - dt.timedelta(days=i)), 100, 80, 60, 5) for i in range(56)]
        self.traer(GA4, dias=56)
        self.assertEqual(servicios.evaluar(Indicador.objects.get(pk=ind.pk), HOY).color, servicios.VERDE)
        self.google.falla_si = solo_keyevents(LectorError("403 permission denied", "permiso"))
        self.traer(GA4, dias=56)
        self.assertEqual(set(self.valores(GA4, "key_events").values()), {5})
        self.assertEqual(servicios.evaluar(Indicador.objects.get(pk=ind.pk), HOY).color, servicios.VERDE)

    def test_si_keyevents_falla_por_cuota_lo_demas_se_guarda_y_se_corta_la_corrida(self):
        self.cargar_ga4(self.dias(GA4))
        self.google.falla_si = solo_keyevents(LectorError("429 quota exhausted", "cuota"))
        res = self.traer(GA4)
        self.assertEqual(res.tipo_error, "cuota")
        self.assertTrue(res.avisos)
        self.assertGreater(len(self.valores(GA4, "sessions")), 0)  # lo leído antes de la cuota quedó guardado

    def test_la_cuota_en_keyevents_corta_el_relleno_despues_de_guardar_el_tramo(self):
        fin = conector.fin_de_fuente(self.con, GA4, HOY)
        self.cargar_ga4([fin - dt.timedelta(days=i) for i in range(95)])
        self.google.falla_si = solo_keyevents(LectorError("429 quota", "cuota"))
        res = self.traer(GA4, relleno=True)
        self.assertEqual((res.tramos, res.tipo_error), (1, "cuota"))  # el primer tramo se guardó y no se insiste
        self.assertGreater(len(self.valores(GA4, "sessions")), 0)

    def test_si_se_acaba_el_tope_justo_antes_de_keyevents_lo_demas_se_guarda(self):
        self.cargar_ga4(self.dias(GA4), leads=3)
        con = ConexionMetricas.objects.get(pk=self.con.pk)
        res = traer_fuente(Medido(self.google, 4), con, GA4, HOY, relleno=False)  # eventos, totales, canales, evento
        self.assertTrue(res.incompleto)
        self.assertEqual(res.error, "")
        self.assertEqual(set(self.valores(GA4, "sessions").values()), {100})
        self.assertEqual(set(self.valores(GA4, "key_events").values()), {None})

    def test_la_proxima_corrida_recupera_las_conversiones(self):
        dias = self.dias(GA4)
        self.cargar_ga4(dias, clave_total=7)
        self.google.falla_si = solo_keyevents(LectorError("500"))
        self.traer(GA4)
        self.assertEqual(set(self.valores(GA4, "key_events").values()), {None})
        self.google.falla_si = None
        res = self.traer(GA4)
        self.assertEqual(res.avisos, [])
        self.assertEqual(set(self.valores(GA4, "key_events").values()), {7})  # el NULL se reemplaza por el dato real


class SearchConsoleTests(Base):
    def test_ctr_se_recalcula_como_clics_sobre_impresiones(self):
        dias = self.dias(GSC)
        self.cargar_gsc(dias, clics=10, impresiones=100)  # la API dice ctr 0.99: se ignora
        self.traer(GSC)
        self.assertEqual(set(self.valores(GSC, "ctr").values()), {0.1})
        self.assertEqual(set(self.valores(GSC, "clicks").values()), {10})
        self.assertEqual(set(self.valores(GSC, "impressions").values()), {100})

    def test_llamadas_con_sitio_cuenta_y_version(self):
        self.cargar_gsc(self.dias(GSC))
        self.traer(GSC)
        for c in self.google.llamadas:
            self.assertEqual(c["slug"], TOOL_GSC)
            self.assertEqual(c["args"]["site_url"], "sc-domain:cliente-a.test")
            self.assertEqual((c["cuenta_id"], c["version"]), ("ca_gsc_a", "20261116_00"))
            self.assertEqual(c["args"]["data_state"], "final")

    def test_se_lee_hasta_hoy_menos_el_rezago(self):
        self.assertEqual(conector.fin_de_fuente(self.con, GSC, HOY), HOY - dt.timedelta(days=3))
        self.assertEqual(conector.fin_de_fuente(self.con, GA4, HOY), HOY - dt.timedelta(days=1))
        ((desde, hasta),) = rango_a_traer(self.con, GSC, HOY, relleno=False)
        self.assertEqual(hasta, dt.date(2026, 11, 26))
        self.assertEqual((hasta - desde).days + 1, 7)

    def test_guarda_solo_las_paginas_con_mas_clics(self):
        self.con.max_paginas = 2
        self.con.save()
        dias = self.dias(GSC, n=2)
        self.cargar_gsc(dias, paginas={"https://x.test/a": 9, "https://x.test/b": 5, "https://x.test/c": 1})
        self.traer(GSC)
        urls = set(
            MetricaDiaria.objects.filter(workspace=self.ws, metrica="page_clicks").values_list("dimension", flat=True)
        )
        self.assertEqual(urls, {"https://x.test/a", "https://x.test/b"})

    def test_pagina_con_start_row(self):
        dias = self.dias(GSC, n=5)
        self.cargar_gsc(dias)
        with mock.patch.object(conector, "GSC_PAGINA", 2):
            self.traer(GSC, dias=5)
        pedidas = [c["args"]["start_row"] for c in self.google.llamadas if c["args"]["dimensions"] == ["date"]]
        self.assertEqual(pedidas, [0, 2, 4])
        self.assertEqual(len(self.valores(GSC, "clicks")), 5)

    def test_sin_rows_es_sin_datos_no_cero(self):
        self.traer(GSC)
        self.assertFalse(MetricaDiaria.objects.filter(workspace=self.ws).exists())

    def test_respeta_el_primer_dia_incompleto_que_informa_la_api(self):
        dias = self.dias(GSC)
        self.cargar_gsc(dias)
        self.google.gsc_meta = {"firstIncompleteDate": dias[-2].isoformat()}
        self.traer(GSC)
        guardados = self.valores(GSC, "clicks")
        self.assertNotIn(dias[-2], guardados)
        self.assertNotIn(dias[-1], guardados)
        self.assertIn(dias[-3], guardados)

    def test_posicion_ponderada_y_ctr_del_periodo_no_son_promedios_de_diarios(self):
        fin = conector.fin_de_fuente(self.con, GSC, HOY)
        filas = []
        for i in range(56):
            dia = fin - dt.timedelta(days=i)
            clics, imp, pos = (1, 10, 2.0) if i % 2 else (90, 900, 10.0)
            filas += [
                MetricaDiaria(workspace=self.ws, fuente=GSC, metrica="clicks", fecha=dia, valor=clics),
                MetricaDiaria(workspace=self.ws, fuente=GSC, metrica="impressions", fecha=dia, valor=imp),
                MetricaDiaria(workspace=self.ws, fuente=GSC, metrica="position", fecha=dia, valor=pos),
            ]
        MetricaDiaria.objects.bulk_create(filas)
        r = resumen.resumen_gsc(self.ws, self.con, HOY)
        ctr = next(f for f in r.filas if f.clave == "ctr")
        pos = next(f for f in r.filas if f.clave == "position")
        self.assertAlmostEqual(ctr.valor, 0.1)  # (14·1 + 14·90) / (14·10 + 14·900)
        self.assertAlmostEqual(pos.valor, (2.0 * 10 + 10.0 * 900) / 910)  # ponderada por impresiones, no 6.0


class FallasTests(Base):
    def test_si_la_api_falla_no_se_escribe_nada(self):
        self.google.error = LectorError("429 quota exceeded", "cuota")
        res = self.traer(GA4)
        self.assertEqual((res.tipo_error, bool(res.error)), ("cuota", True))
        self.assertFalse(MetricaDiaria.objects.exists())
        self.assertFalse(PuntoIndicador.objects.exists())

    def test_falla_a_mitad_conserva_lo_ya_guardado_y_no_inventa_ceros(self):
        dias = self.dias(GA4)
        self.cargar_ga4(dias)
        self.traer(GA4)
        antes = self.valores(GA4, "sessions")
        self.google.error = LectorError("503 backend error")
        self.traer(GA4)
        self.assertEqual(self.valores(GA4, "sessions"), antes)

    def test_el_semaforo_queda_gris_no_rojo_cuando_la_api_falla(self):
        ind = Indicador.objects.create(workspace=self.ws, nombre="Sesiones", fuente="ga4", metrica="sessions")
        self.google.error = LectorError("403 permission denied", "permiso")
        self.traer(GA4)
        e = servicios.evaluar(Indicador.objects.get(pk=ind.pk), HOY)
        self.assertEqual(e.color, servicios.GRIS)
        self.assertIn("Sin datos", e.razon)

    def test_con_historia_previa_una_falla_no_vuelve_rojo_al_indicador(self):
        ind = Indicador.objects.create(workspace=self.ws, nombre="Sesiones", fuente="ga4", metrica="sessions")
        fin = conector.fin_de_fuente(self.con, GA4, HOY)
        MetricaDiaria.objects.bulk_create(
            [
                MetricaDiaria(
                    workspace=self.ws, fuente=GA4, metrica="sessions", fecha=fin - dt.timedelta(days=i), valor=100
                )
                for i in range(56)
            ]
        )
        conector.sincronizar_indicadores(self.ws, GA4, fin - dt.timedelta(days=55), fin)
        self.assertEqual(servicios.evaluar(ind, HOY).color, servicios.VERDE)
        self.google.error = LectorError("429 quota", "cuota")
        self.traer(GA4)
        self.assertEqual(servicios.evaluar(Indicador.objects.get(pk=ind.pk), HOY).color, servicios.VERDE)

    def test_clasificacion_de_errores(self):
        self.assertEqual(conector.clasificar_error("HTTP 429 Too Many Requests"), "cuota")
        self.assertEqual(conector.clasificar_error("RESOURCE_EXHAUSTED: tokens"), "cuota")
        self.assertEqual(conector.clasificar_error("403 PERMISSION_DENIED"), "permiso")
        self.assertEqual(conector.clasificar_error("algo raro"), "otro")

    def test_el_lector_traduce_los_fallos_de_composio(self):
        sdk = mock.Mock()
        sdk.tools.execute.return_value = {"successful": False, "error": "403 Forbidden: sin acceso", "data": {}}
        lector = LectorComposio(api_key="k", pausa=0)
        lector._cliente = sdk
        with self.assertRaises(LectorError) as ctx:
            lector.ejecutar(TOOL_GA4, {}, user_id="u", cuenta_id="c", version="v")
        self.assertEqual(ctx.exception.tipo, "permiso")
        sdk.tools.execute.side_effect = TimeoutError("timeout")
        with self.assertRaises(LectorError):
            lector.ejecutar(TOOL_GA4, {}, user_id="u", cuenta_id="c", version="v")

    def test_el_lector_acepta_data_como_texto_json_o_vacia(self):
        sdk = mock.Mock()
        lector = LectorComposio(api_key="k", pausa=0)
        lector._cliente = sdk
        sdk.tools.execute.return_value = {"successful": True, "data": '{"rows": []}'}
        self.assertEqual(lector.ejecutar(TOOL_GSC, {}, user_id="u", cuenta_id="c", version="v"), {"rows": []})
        sdk.tools.execute.return_value = {"successful": True, "data": None}
        self.assertEqual(lector.ejecutar(TOOL_GSC, {}, user_id="u", cuenta_id="c", version="v"), {})
        sdk.tools.execute.assert_called_with(TOOL_GSC, arguments={}, user_id="u", connected_account_id="c", version="v")

    def test_sin_clave_de_composio_falla_antes_de_enviar_nada(self):
        with self.assertRaises(LectorError) as ctx:
            LectorComposio(api_key="", pausa=0).ejecutar(TOOL_GA4, {}, user_id="u", cuenta_id="c", version="v")
        self.assertIn("COMPOSIO_API_KEY", str(ctx.exception))


class RellenoTests(Base):
    def todo(self, fuente):
        n = 95
        dias = [conector.fin_de_fuente(self.con, fuente, HOY) - dt.timedelta(days=i) for i in range(n)]
        if fuente == GA4:
            self.cargar_ga4(dias, leads=2)
        else:
            self.cargar_gsc(dias)

    def test_relleno_de_90_dias_en_tramos_de_30_del_mas_reciente_al_mas_antiguo(self):
        tramos = rango_a_traer(self.con, GSC, HOY, relleno=True)
        self.assertEqual(len(tramos), 3)
        self.assertEqual(tramos[0][1], HOY - dt.timedelta(days=3))
        self.assertTrue(all((h - d).days + 1 <= 30 for d, h in tramos))
        self.assertEqual(tramos[-1][0], HOY - dt.timedelta(days=90))

    def test_el_relleno_trae_los_90_dias_y_marca_hasta_donde_llego(self):
        self.todo(GSC)
        res = self.traer(GSC, relleno=True)
        self.assertEqual((res.tramos, res.error), (3, ""))
        self.assertEqual(len(self.valores(GSC, "clicks")), 88)  # de hoy-90 a hoy-3, ambos incluidos
        self.con.refresh_from_db()
        self.assertEqual(self.con.gsc_cubierto_desde, HOY - dt.timedelta(days=90))
        self.assertEqual(self.traer(GSC, relleno=True).tramos, 0)  # ya está completo

    def test_con_tope_de_llamadas_se_corta_y_la_proxima_corrida_sigue(self):
        self.todo(GSC)
        con = ConexionMetricas.objects.get(pk=self.con.pk)
        primero = traer_fuente(Medido(self.google, 4), con, GSC, HOY, relleno=True)  # 2 llamadas por tramo
        self.assertTrue(primero.incompleto)
        self.assertEqual(primero.tramos, 2)
        self.assertEqual(primero.error, "")  # no es un error
        con.refresh_from_db()
        marca = con.gsc_cubierto_desde
        self.assertIsNotNone(marca)
        antes = len(self.valores(GSC, "clicks"))
        segundo = traer_fuente(Medido(self.google, 100), con, GSC, HOY, relleno=True)
        self.assertEqual((segundo.tramos, segundo.incompleto), (1, False))
        self.assertGreater(len(self.valores(GSC, "clicks")), antes)
        self.assertEqual(len(self.valores(GSC, "clicks")), 88)

    def test_si_la_cuota_se_agota_a_mitad_del_relleno_se_conserva_el_avance(self):
        self.todo(GSC)
        self.google.error_tras = (4, LectorError("429 quota", "cuota"))  # el tercer tramo falla
        res = self.traer(GSC, relleno=True)
        self.assertEqual((res.tramos, res.tipo_error), (2, "cuota"))
        self.con.refresh_from_db()
        self.assertEqual(self.con.gsc_cubierto_desde, HOY - dt.timedelta(days=3) - dt.timedelta(days=59))
        self.assertGreater(len(self.valores(GSC, "clicks")), 0)

    def test_el_relleno_de_ga4_busca_los_eventos_una_sola_vez(self):
        self.todo(GA4)
        self.traer(GA4, relleno=True)
        busquedas = [c for c in self.google.llamadas if [d["name"] for d in c["args"]["dimensions"]] == ["eventName"]]
        self.assertEqual(len(busquedas), 1)


class SemaforoAlimentadoTests(Base):
    def test_los_valores_pasan_a_los_indicadores_sin_duplicar_y_sin_nulls(self):
        ind = Indicador.objects.create(workspace=self.ws, nombre="Sesiones", fuente="ga4", metrica="sessions")
        ind_lead = Indicador.objects.create(workspace=self.ws, nombre="Leads", fuente="ga4", metrica="key_event@lead")
        ind_compra = Indicador.objects.create(
            workspace=self.ws, nombre="Compras", fuente="ga4", metrica="key_event@compra"
        )
        otro = Indicador.objects.create(workspace=self.ws, nombre="Clics", fuente="search_console", metrica="clicks")
        dias = self.dias(GA4)
        self.cargar_ga4(dias, leads=3)
        self.traer(GA4)
        self.traer(GA4)  # idempotente
        self.assertEqual(PuntoIndicador.objects.filter(indicador=ind).count(), len(dias))
        self.assertEqual(PuntoIndicador.objects.filter(indicador=ind_lead).count(), len(dias))
        self.assertFalse(PuntoIndicador.objects.filter(indicador=ind_compra).exists())  # NULL no pasa: ni 0 ni punto
        self.assertFalse(PuntoIndicador.objects.filter(indicador=otro).exists())

    def test_el_semaforo_calcula_sobre_lo_que_trajo_el_conector(self):
        Indicador.objects.create(
            workspace=self.ws, nombre="Sesiones", fuente="ga4", metrica="sessions", umbral_amarillo=10, umbral_rojo=25
        )
        fin = conector.fin_de_fuente(self.con, GA4, HOY)
        dias = [fin - dt.timedelta(days=i) for i in range(56)]
        self.google.ga4[("date",)] = [(d8(d), 60 if i < 28 else 100, 1, 1, 0) for i, d in enumerate(dias)]
        self.traer(GA4, dias=56)
        evs = servicios.evaluar_workspace(self.ws, HOY)
        self.assertEqual((evs[0].color, round(evs[0].cambio_pct)), (servicios.ROJO, -40))

    def test_un_indicador_de_otro_cliente_no_recibe_datos_de_este(self):
        ajeno = Indicador.objects.create(workspace=self.ws_b, nombre="Sesiones", fuente="ga4", metrica="sessions")
        self.cargar_ga4(self.dias(GA4))
        self.traer(GA4)
        self.assertFalse(PuntoIndicador.objects.filter(indicador=ajeno).exists())

    def test_el_calculo_del_semaforo_no_cambio(self):
        import pathlib

        fuente = pathlib.Path(servicios.__file__).read_text()
        self.assertNotIn("MetricaDiaria", fuente)  # el semáforo sigue leyendo solo PuntoIndicador


class AislamientoTests(Base):
    def test_cada_cliente_usa_su_propia_propiedad_cuenta_y_sitio(self):
        otro = self.conexion(self.ws_b, "987654321", "https://cliente-b.test/", [], "b")
        dias = self.dias(GA4)
        self.cargar_ga4(dias, sesiones=100)
        self.traer(GA4)
        google_b = FakeGoogle()
        google_b.ga4[("date",)] = [(d8(d), 7, 7, 7, 1) for d in dias]
        traer_fuente(Medido(google_b, 100), otro, GA4, HOY, relleno=False)
        self.assertEqual(google_b.llamadas[0]["args"]["property"], "properties/987654321")
        self.assertEqual(google_b.llamadas[0]["cuenta_id"], "ca_ga_b")
        self.assertEqual(set(self.valores(GA4, "sessions", ws=self.ws).values()), {100})
        self.assertEqual(set(self.valores(GA4, "sessions", ws=self.ws_b).values()), {7})

    def test_el_resumen_de_un_cliente_no_ve_los_datos_de_otro(self):
        self.conexion(self.ws_b, "987654321", "https://cliente-b.test/", [], "b")
        fin = conector.fin_de_fuente(self.con, GA4, HOY)
        for ws, canal in ((self.ws, "Canal A"), (self.ws_b, "Canal B")):
            MetricaDiaria.objects.bulk_create(
                [
                    MetricaDiaria(
                        workspace=ws,
                        fuente=GA4,
                        metrica="channel_sessions",
                        dimension=canal,
                        fecha=fin - dt.timedelta(days=i),
                        valor=5,
                    )
                    for i in range(56)
                ]
            )
        canales = [f.etiqueta for f in resumen.resumen_workspace(self.ws, HOY)["ga4"].desglose]
        self.assertEqual(canales, ["Canal A"])

    def test_dos_clientes_con_la_misma_metrica_y_valores_distintos_no_se_mezclan(self):
        self.conexion(self.ws_b, "987654321", "https://cliente-b.test/", [], "b")
        fin = conector.fin_de_fuente(self.con, GA4, HOY)
        for ws, valor in ((self.ws, 100), (self.ws_b, 7)):
            MetricaDiaria.objects.bulk_create(
                [
                    MetricaDiaria(
                        workspace=ws, fuente=GA4, metrica="sessions", fecha=fin - dt.timedelta(days=i), valor=valor
                    )
                    for i in range(56)
                ]
            )
        a = next(f for f in resumen.resumen_workspace(self.ws, HOY)["ga4"].filas if f.clave == "sessions")
        b = next(f for f in resumen.resumen_workspace(self.ws_b, HOY)["ga4"].filas if f.clave == "sessions")
        self.assertEqual((a.valor, b.valor), (2800, 196))

    def test_la_vista_interna_rechaza_a_quien_no_es_del_cliente(self):
        navegador = Client()
        navegador.force_login(self.owner)  # miembro de A, no de B
        self.assertEqual(navegador.get(f"/workspace/{self.ws.id}/metricas/").status_code, 200)
        self.assertEqual(navegador.get(f"/workspace/{self.ws_b.id}/metricas/").status_code, 403)

    def test_el_cliente_no_abre_la_vista_interna(self):
        from django.core.exceptions import PermissionDenied
        from django.test import RequestFactory

        from apps.indicadores import views

        peticion = RequestFactory().get("/")
        peticion.user = self.cliente
        with self.assertRaises(PermissionDenied):
            views.metricas_workspace(peticion, self.ws.id)

    def test_la_vista_de_todos_los_clientes_solo_lista_los_del_usuario(self):
        self.conexion(self.ws_b, "987654321", "https://cliente-b.test/", [], "b")
        navegador = Client()
        navegador.force_login(self.owner)
        r = navegador.get("/metricas/")
        self.assertContains(r, "Cliente A")
        self.assertNotContains(r, "Cliente B")


class PortalMetricasTests(Base):
    def portal(self):
        token = MagicLinkToken.objects.create(user=self.cliente, workspace=self.ws)
        navegador = Client()
        navegador.post(f"/portal/{token.token}/")
        return navegador

    def sembrar(self, ws=None, caida=False):
        ws = ws or self.ws
        con = ConexionMetricas.objects.get(workspace=ws)
        fin_ga, fin_gsc = (
            conector.fin_de_fuente(con, GA4, servicios.hoy_del_cliente(ws)),
            conector.fin_de_fuente(con, GSC, servicios.hoy_del_cliente(ws)),
        )
        filas = []
        for i in range(56):
            actual = i < 28
            for metrica, dim, valor in (
                ("sessions", "", (60 if caida else 100) if actual else 100),
                ("users", "", 80),
                ("engaged_sessions", "", 50),
                ("channel_sessions", "Organic Search", 70),
            ):
                filas.append(
                    MetricaDiaria(
                        workspace=ws,
                        fuente=GA4,
                        metrica=metrica,
                        dimension=dim,
                        fecha=fin_ga - dt.timedelta(days=i),
                        valor=valor,
                    )
                )
            for metrica, dim, valor in (
                ("clicks", "", 10),
                ("impressions", "", 100),
                ("position", "", 4.0),
                ("page_clicks", "https://secreta.test/pagina-interna", 3),
            ):
                filas.append(
                    MetricaDiaria(
                        workspace=ws,
                        fuente=GSC,
                        metrica=metrica,
                        dimension=dim,
                        fecha=fin_gsc - dt.timedelta(days=i),
                        valor=valor,
                    )
                )
        MetricaDiaria.objects.bulk_create(filas)

    def test_sin_datos_no_hay_pestana_y_la_pagina_dice_que_pronto(self):
        navegador = self.portal()
        cuerpo = navegador.get("/portal/").content.decode()
        self.assertNotIn("/portal/metrics/", cuerpo)
        self.assertIn("Pronto vas a ver tus métricas", navegador.get("/portal/metrics/").content.decode())

    def test_con_datos_aparece_la_pestana_y_solo_agregados(self):
        self.sembrar()
        navegador = self.portal()
        self.assertIn("/portal/metrics/", navegador.get("/portal/").content.decode())
        cuerpo = navegador.get("/portal/metrics/").content.decode()
        for esperado in ("Visitas al sitio", "Clics desde Google", "Porcentaje de clics (CTR)", "Organic Search"):
            self.assertIn(esperado, cuerpo)
        self.assertNotIn("secreta.test", cuerpo)  # el detalle por página es solo interno
        self.assertNotIn("Páginas con más clics", cuerpo)

    def test_lenguaje_neutro_aunque_haya_una_caida(self):
        self.sembrar(caida=True)
        cuerpo = self.portal().get("/portal/metrics/").content.decode()
        self.assertIn("Bajó 40% frente al período anterior", cuerpo)
        for prohibida in ("sem-rojo", "sem-badge", "caída", "Caída", "alerta", "Alerta", "umbral"):
            self.assertNotIn(prohibida, cuerpo)

    def test_un_evento_inexistente_se_muestra_sin_datos_no_como_cero(self):
        self.sembrar()
        fin = conector.fin_de_fuente(self.con, GA4, servicios.hoy_del_cliente(self.ws))
        MetricaDiaria.objects.bulk_create(
            [
                MetricaDiaria(
                    workspace=self.ws,
                    fuente=GA4,
                    metrica="key_event",
                    dimension="compra",
                    fecha=fin - dt.timedelta(days=i),
                    valor=None,
                )
                for i in range(56)
            ]
        )
        cuerpo = self.portal().get("/portal/metrics/").content.decode()
        self.assertIn("compra", cuerpo)
        self.assertIn("Sin datos todavía", cuerpo)
        self.assertNotIn("no existe en GA4", cuerpo)  # la nota interna no llega al cliente

    def test_la_vista_interna_si_muestra_paginas_y_la_nota(self):
        self.sembrar()
        navegador = Client()
        navegador.force_login(self.owner)
        cuerpo = navegador.get(f"/workspace/{self.ws.id}/metricas/").content.decode()
        self.assertIn("secreta.test/pagina-interna", cuerpo)
        self.assertIn("Páginas con más clics", cuerpo)

    def test_el_portal_solo_muestra_los_datos_de_su_cliente(self):
        self.conexion(self.ws_b, "987654321", "https://cliente-b.test/", [], "b")
        self.sembrar(self.ws_b)
        MetricaDiaria.objects.filter(workspace=self.ws_b, metrica="channel_sessions").update(
            dimension="Canal Secreto de B"
        )
        self.sembrar(self.ws)
        cuerpo = self.portal().get("/portal/metrics/").content.decode()
        self.assertNotIn("Canal Secreto de B", cuerpo)

    def test_el_total_de_eventos_clave_se_muestra_al_cliente(self):
        self.sembrar()
        fin = conector.fin_de_fuente(self.con, GA4, servicios.hoy_del_cliente(self.ws))
        MetricaDiaria.objects.bulk_create(
            [
                MetricaDiaria(
                    workspace=self.ws, fuente=GA4, metrica="key_events", fecha=fin - dt.timedelta(days=i), valor=5
                )
                for i in range(56)
            ]
        )
        cuerpo = self.portal().get("/portal/metrics/").content.decode()
        self.assertIn("Conversiones (eventos clave en total)", cuerpo)

    def test_la_pestana_reportes_aparece_cuando_hay_indicadores(self):
        navegador = self.portal()
        self.assertNotIn("/portal/reports/", navegador.get("/portal/").content.decode())
        Indicador.objects.create(workspace=self.ws, nombre="Clics")
        self.assertIn("/portal/reports/", navegador.get("/portal/").content.decode())

    def test_diseno_para_movil_y_escritorio(self):
        self.sembrar()
        cuerpo = self.portal().get("/portal/metrics/").content.decode()
        self.assertIn("minmax(210px,1fr)", cuerpo)  # tarjetas que se reacomodan
        self.assertIn("@media (max-width:520px)", cuerpo)


class ComandosTests(Base):
    def correr(self, comando, *args, **kw):
        salida = StringIO()
        call_command(comando, *args, stdout=salida, **kw)
        return salida.getvalue()

    def con_google(self, google=None):
        google = google or self.google
        return mock.patch(CMD, return_value=google)

    def hoy_real(self):
        return servicios.hoy_del_cliente(self.ws)

    def test_trae_las_metricas_de_los_clientes_activos(self):
        hoy = self.hoy_real()
        self.cargar_ga4(self.dias(GA4, hoy), leads=2)
        self.cargar_gsc(self.dias(GSC, hoy))
        with self.con_google():
            salida = self.correr("traer_metricas", "--espacio", "Cliente A")
        self.assertIn("Google Analytics", salida)
        self.assertGreater(MetricaDiaria.objects.filter(workspace=self.ws, fuente=GA4).count(), 0)
        self.assertGreater(MetricaDiaria.objects.filter(workspace=self.ws, fuente=GSC).count(), 0)
        self.con.refresh_from_db()
        self.assertIsNotNone(self.con.ga4_ultima_lectura)
        self.assertEqual(self.con.ga4_error, "")

    def test_un_cliente_apagado_no_se_toca(self):
        self.con.activo = False
        self.con.save()
        with self.con_google() as clase:
            salida = self.correr("traer_metricas")
        clase.assert_not_called()  # ni siquiera se crea el lector
        self.assertEqual(self.google.llamadas, [])
        self.assertIn("No hay clientes", salida)

    def test_dry_run_no_llama_ni_guarda(self):
        with self.con_google() as clase:
            salida = self.correr("traer_metricas", "--dry-run", "--relleno")
        clase.assert_not_called()
        self.assertEqual(self.google.llamadas, [])
        self.assertFalse(MetricaDiaria.objects.exists())
        self.assertIn("[dry-run]", salida)
        self.assertEqual(salida.count("–"), 6)  # 3 tramos de GA4 y 3 de Search Console

    def test_una_falla_avisa_una_vez_por_problema_y_se_borra_al_recuperarse(self):
        self.google.error = LectorError("403 permission denied", "permiso")
        mail.outbox.clear()
        with self.con_google():
            self.correr("traer_metricas")
            self.correr("traer_metricas")  # al día siguiente, el mismo problema
        self.assertEqual(
            len([m for m in mail.outbox if "No se pudieron traer" in m.subject]), 2
        )  # GA4 y Search Console, 1 vez cada una
        self.assertIn("volver a conectar", mail.outbox[0].body)
        self.assertIn("no se pinta de rojo", mail.outbox[0].body)
        self.con.refresh_from_db()
        self.assertIn("permission denied", self.con.ga4_error)
        self.google.error = None
        with self.con_google():
            self.correr("traer_metricas")
        self.con.refresh_from_db()
        self.assertEqual((self.con.ga4_error, self.con.gsc_error), ("", ""))

    def test_con_la_cuota_agotada_se_corta_toda_la_corrida(self):
        otro = self.conexion(self.ws_b, "987654321", "https://cliente-b.test/", [], "b")
        self.google.error = LectorError("429 quota", "cuota")
        with self.con_google():
            salida = self.correr("traer_metricas")
        self.assertIn("Cuota agotada", salida)
        self.assertEqual(len(self.google.llamadas), 1)  # no se insiste con los demás clientes
        otro.refresh_from_db()
        self.assertEqual(otro.ga4_error, "")

    def test_tope_de_llamadas(self):
        self.cargar_ga4(self.dias(GA4, self.hoy_real()), leads=2)
        with self.con_google():
            salida = self.correr("traer_metricas", "--max-llamadas", "2")
        self.assertIn("Tope de 2 llamadas", salida)
        self.assertEqual(len(self.google.llamadas), 2)

    def test_configurar_metricas_valida_y_empieza_apagado(self):
        ConexionMetricas.objects.all().delete()
        self.correr(
            "configurar_metricas",
            "--espacio",
            "Cliente A",
            "--ga4-propiedad",
            "properties/555",
            "--gsc-sitio",
            "sc-domain:x.test",
            "--eventos",
            "lead, compra ,",
            "--cuenta-ga4",
            "ca_1",
            "--cuenta-gsc",
            "ca_2",
        )
        con = ConexionMetricas.objects.get(workspace=self.ws)
        self.assertFalse(con.activo)
        self.assertEqual((con.propiedad_ga4, con.eventos_clave), ("properties/555", ["lead", "compra"]))
        self.assertTrue(con.composio_user_id.startswith("cronopios-"))
        with self.assertRaises(CommandError):
            self.correr("configurar_metricas", "--espacio", "Cliente A", "--ga4-propiedad", "abc")
        with self.assertRaises(CommandError):
            self.correr("configurar_metricas", "--espacio", "Cliente A", "--gsc-sitio", "ejemplo.com")
        self.correr("configurar_metricas", "--espacio", "Cliente A", "--activo", "si")
        self.assertTrue(ConexionMetricas.objects.get(workspace=self.ws).activo)

    def test_no_se_activa_sin_una_fuente_completa(self):
        ConexionMetricas.objects.all().delete()
        with self.assertRaises(CommandError):
            self.correr(
                "configurar_metricas", "--espacio", "Cliente A", "--ga4-propiedad", "123", "--activo", "si"
            )  # falta la cuenta

    @override_settings(COMPOSIO_GA4_AUTH_CONFIG_ID="ac_ga4")
    def test_enlace_de_autorizacion(self):
        lector = mock.Mock()
        lector.crear_enlace.return_value = ("https://connect.example/x", "ca_nueva")
        lector.estado_cuenta.return_value = "ACTIVE"
        with mock.patch("apps.indicadores.management.commands.configurar_metricas.LectorComposio", return_value=lector):
            salida = self.correr("configurar_metricas", "--espacio", "Cliente A", "--enlace", "ga4", "--verificar")
        lector.crear_enlace.assert_called_once_with("cronopios-a", "ac_ga4")
        self.assertIn("https://connect.example/x", salida)
        self.assertEqual(ConexionMetricas.objects.get(workspace=self.ws).ga4_cuenta_id, "ca_nueva")
        self.assertIn("ACTIVE", salida)

    def test_guardar_registros_es_idempotente_y_no_pisa_con_null(self):
        regs = [("sessions", "", HOY, 10.0), ("key_event", "x", HOY, None)]
        a = guardar_registros(self.ws, GA4, regs)
        b = guardar_registros(self.ws, GA4, regs)
        self.assertEqual((a.nuevos, a.nulos, b.nuevos, b.actualizados), (2, 1, 0, 0))
        guardar_registros(self.ws, GA4, [("sessions", "", HOY, None)])
        self.assertEqual(MetricaDiaria.objects.get(workspace=self.ws, metrica="sessions").valor, 10.0)
        guardar_registros(self.ws, GA4, [("sessions", "", HOY, 12.0)])
        self.assertEqual(MetricaDiaria.objects.get(workspace=self.ws, metrica="sessions").valor, 12.0)
        self.assertEqual(MetricaDiaria.objects.filter(workspace=self.ws).count(), 2)


class AvisoDeConversionesTests(Base):
    """El aviso (no error) cuando las conversiones no se pudieron leer: se ve, se avisa una vez y se borra."""

    def correr(self, *args):
        salida = StringIO()
        call_command("traer_metricas", *args, stdout=salida)
        return salida.getvalue()

    def preparar(self):
        self.cargar_ga4(self.dias(GA4, servicios.hoy_del_cliente(self.ws)), leads=2)
        self.google.falla_si = solo_keyevents(LectorError("400 metric keyEvents not compatible"))

    def test_el_comando_guarda_el_aviso_lo_informa_y_avisa_por_correo_una_sola_vez(self):
        self.con.gsc_cuenta_id = ""  # solo GA4 en esta prueba
        self.con.save()
        self.preparar()
        mail.outbox.clear()
        with mock.patch(CMD, return_value=self.google):
            salida = self.correr()
            self.correr()  # al día siguiente, el mismo problema
        self.assertIn("AVISO", salida)
        self.assertIn("conversiones", salida)
        self.con.refresh_from_db()
        self.assertIn("keyEvents", self.con.ga4_aviso)
        self.assertEqual(self.con.ga4_error, "")  # no es un error
        self.assertIsNotNone(self.con.ga4_ultima_lectura)  # la lectura se considera hecha
        avisos = [m for m in mail.outbox if "Conversiones sin dato" in m.subject]
        self.assertEqual(len(avisos), 1)
        self.assertIn("nunca rojo y nunca 0", avisos[0].body)
        self.assertGreater(MetricaDiaria.objects.filter(workspace=self.ws, metrica="sessions").count(), 0)

    def test_el_aviso_se_borra_cuando_las_conversiones_vuelven(self):
        self.con.gsc_cuenta_id = ""
        self.con.save()
        self.preparar()
        with mock.patch(CMD, return_value=self.google):
            self.correr()
            self.con.refresh_from_db()
            self.assertTrue(self.con.ga4_aviso)
            self.google.falla_si = None
            self.correr()
        self.con.refresh_from_db()
        self.assertEqual(self.con.ga4_aviso, "")

    def test_la_vista_interna_muestra_el_aviso_y_la_agencia_lo_marca(self):
        self.con.ga4_aviso = "No se pudieron leer las conversiones (keyEvents) del 01/11 al 07/11: 400"
        self.con.save()
        navegador = Client()
        navegador.force_login(self.owner)
        self.assertContains(navegador.get(f"/workspace/{self.ws.id}/metricas/"), "Aviso de GA4")
        self.assertContains(navegador.get("/metricas/"), "Con aviso")

    def test_el_cliente_ve_las_conversiones_sin_datos_no_cero_ni_el_motivo(self):
        self.con.ga4_aviso = "No se pudieron leer las conversiones (keyEvents): 400 INTERNAL-DETAIL"
        self.con.save()
        fin = conector.fin_de_fuente(self.con, GA4, servicios.hoy_del_cliente(self.ws))
        MetricaDiaria.objects.bulk_create(
            [
                MetricaDiaria(
                    workspace=self.ws, fuente=GA4, metrica="sessions", fecha=fin - dt.timedelta(days=i), valor=100
                )
                for i in range(56)
            ]
        )
        token = MagicLinkToken.objects.create(user=self.cliente, workspace=self.ws)
        navegador = Client()
        navegador.post(f"/portal/{token.token}/")
        cuerpo = navegador.get("/portal/metrics/").content.decode()
        self.assertIn("Conversiones (eventos clave en total)", cuerpo)
        self.assertIn("Sin datos todavía", cuerpo)
        self.assertNotIn("INTERNAL-DETAIL", cuerpo)
        self.assertNotIn("sem-badge", cuerpo)


class CargarIndicadorCsvTests(Base):
    def cargar(self, contenido, nombre="Clics"):
        import os
        import tempfile

        Indicador.objects.get_or_create(workspace=self.ws, nombre=nombre)
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, encoding="utf-8") as f:
            f.write(contenido)
            ruta = f.name
        try:
            call_command(
                "cargar_indicador", "--espacio", "Cliente A", "--nombre", nombre, "--archivo", ruta, stdout=StringIO()
            )
        finally:
            os.unlink(ruta)

    def test_formato_valido_con_o_sin_encabezado_y_lineas_en_blanco(self):
        self.cargar("fecha,valor\n2026-11-01,10\n\n2026-11-02,12.5\n")
        self.cargar("2026-11-03,7\n")
        self.assertEqual(PuntoIndicador.objects.count(), 3)
        self.assertEqual(PuntoIndicador.objects.get(fecha=dt.date(2026, 11, 2)).valor, 12.5)

    def test_coma_decimal_o_tres_columnas_se_rechazan_y_no_se_carga_nada(self):
        for malo in ("2026-11-01,10\n2026-11-02,12,5\n", "2026-11-01,10,\n", "2026-11-01;10\n"):
            with self.assertRaises(CommandError, msg=malo):
                self.cargar(malo)
        self.assertEqual(PuntoIndicador.objects.count(), 0)

    def test_valor_vacio_o_no_numerico_se_rechaza(self):
        for malo in (
            "2026-11-01,10\n2026-11-02,\n",
            "2026-11-01,10\n2026-11-02,abc\n",
            "2026-11-01,10\n2026-11-02,nan\n",
        ):
            with self.assertRaises(CommandError, msg=malo):
                self.cargar(malo)
        self.assertEqual(PuntoIndicador.objects.count(), 0)

    def test_recargar_una_fecha_la_reemplaza(self):
        self.cargar("2026-11-01,10\n")
        self.cargar("2026-11-01,99\n")
        self.assertEqual(PuntoIndicador.objects.get().valor, 99)
