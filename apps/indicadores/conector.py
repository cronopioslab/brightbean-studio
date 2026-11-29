"""Cronopios: conector de métricas (GA4 y Search Console vía Composio).

Mismo patrón que ``publicar_linkedin`` y ``publicar_meta``: todo lo que habla con
Composio vive en ``LectorComposio`` (adaptador aislado); el resto es Django puro y
las pruebas lo reemplazan por un lector falso. Esto SOLO lee: nunca escribe en GA4
ni en Search Console.

Reglas de datos (las que importan para que el semáforo no mienta):

* ``data.rows`` puede faltar: eso es «sin datos», nunca 0.
* Un 0 es un cero medido. «Sin dato» se guarda como NULL (o no se guarda).
* Un evento clave que no existe en GA4 se guarda como NULL, no como 0.
* Nunca se pisa un valor real con NULL: una respuesta vacía por una falla rara de
  la API no puede borrar historia.
* Releer un día reemplaza su valor (idempotente): ``UNIQUE`` por métrica y día.
* CTR = clics / impresiones (recalculado, nunca promediado); la posición se pondera
  por impresiones al agregar.
* Si la API falla no se escribe nada: el semáforo se queda con lo que tenía (gris
  si no hay datos), nunca rojo por un cero inventado.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import time
from dataclasses import dataclass, field

from django.conf import settings
from django.db import transaction

from .models import ConexionMetricas, Indicador, MetricaDiaria, PuntoIndicador

logger = logging.getLogger(__name__)

TOOL_GA4 = "GOOGLE_ANALYTICS_RUN_REPORT"
TOOL_GSC = "GOOGLE_SEARCH_CONSOLE_SEARCH_ANALYTICS_QUERY"
GA4_PAGINA = 10000  # la herramienta admite hasta 250000 filas por llamada
GSC_PAGINA = 5000  # el esquema dice hasta 25000, pero su propio texto dice 5000: se usa el seguro
MAX_PAGINAS_POR_CONSULTA = 50  # tope de seguridad contra bucles
TRAMO_DIAS = 30
DIAS_BUSQUEDA_EVENTOS = 90

GA4, GSC = MetricaDiaria.Fuente.GA4.value, MetricaDiaria.Fuente.SEARCH_CONSOLE.value

# (metrica, dimension, fecha, valor | None)
Registro = tuple[str, str, dt.date, "float | None"]
Aviso = tuple[str, str]  # (tipo, mensaje): algo falló pero lo demás se guardó


# ---------------------------------------------------------------------------
# Errores
# ---------------------------------------------------------------------------


class LectorError(Exception):
    """La API no entregó datos. ``tipo``: cuota, permiso u otro."""

    def __init__(self, mensaje: str, tipo: str = "otro"):
        super().__init__(mensaje)
        self.tipo = tipo


class PresupuestoAgotadoError(Exception):
    """Se alcanzó el tope de llamadas de esta corrida (no es un error: se sigue mañana)."""


def clasificar_error(mensaje: str) -> str:
    m = (mensaje or "").lower()
    if any(k in m for k in ("429", "quota", "resource_exhausted", "rate limit", "ratelimit", "too many")):
        return "cuota"
    if any(
        k in m
        for k in ("403", "401", "permission", "unauthor", "invalid_grant", "expired", "not connected", "forbidden")
    ):
        return "permiso"
    return "otro"


# ---------------------------------------------------------------------------
# Adaptador de Composio
# ---------------------------------------------------------------------------


class LectorComposio:
    """Capa fina sobre el SDK de Composio. Importa el paquete recién al usarlo, así
    el resto de la app (y las pruebas) no necesitan ni el paquete ni la clave."""

    def __init__(self, api_key: str | None = None, pausa: float | None = None):
        self.api_key = api_key if api_key is not None else getattr(settings, "COMPOSIO_API_KEY", "")
        self.pausa = pausa if pausa is not None else getattr(settings, "METRICAS_PAUSA_SEGUNDOS", 1.0)
        self._cliente = None

    def _sdk(self):
        if self._cliente is None:
            if not self.api_key:
                raise LectorError("Falta COMPOSIO_API_KEY en el .env del servidor.", "permiso")
            try:
                from composio import Composio
            except ImportError as exc:  # pragma: no cover - depende de la instalación
                raise LectorError("El paquete «composio» no está instalado en el servidor.") from exc
            self._cliente = Composio(api_key=self.api_key)
        return self._cliente

    def ejecutar(self, slug: str, argumentos: dict, *, user_id: str, cuenta_id: str, version: str) -> dict:
        """Una llamada de solo lectura. Devuelve ``data`` (un dict, posiblemente sin ``rows``)."""
        sdk = self._sdk()
        if self.pausa:
            time.sleep(self.pausa)
        try:
            resp = sdk.tools.execute(
                slug, arguments=argumentos, user_id=user_id, connected_account_id=cuenta_id, version=version
            )
        except LectorError:
            raise
        except Exception as exc:
            raise LectorError(f"Composio falló: {exc}", clasificar_error(str(exc))) from exc
        if not isinstance(resp, dict) or not resp.get("successful"):
            mensaje = (
                str((resp or {}).get("error") if isinstance(resp, dict) else resp)
                or "Composio rechazó la consulta sin dar motivo."
            )
            raise LectorError(mensaje, clasificar_error(mensaje))
        data = resp.get("data")
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError as exc:
                raise LectorError("Composio devolvió una respuesta que no se pudo leer.") from exc
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise LectorError("Composio devolvió una respuesta inesperada.")
        return data

    def crear_enlace(self, user_id: str, auth_config_id: str) -> tuple[str, str]:
        """Enlace para que el cliente (o la agencia) autorice la lectura. Devuelve (enlace, id de cuenta)."""
        if not auth_config_id:
            raise LectorError(
                "Falta el id de la configuración de autenticación de Composio (ver el archivo de activación)."
            )
        try:
            solicitud = self._sdk().connected_accounts.link(user_id=user_id, auth_config_id=auth_config_id)
        except LectorError:
            raise
        except Exception as exc:
            raise LectorError(f"Composio no pudo crear el enlace: {exc}", clasificar_error(str(exc))) from exc
        return solicitud.redirect_url, solicitud.id

    def estado_cuenta(self, cuenta_id: str) -> str:
        try:
            return str(getattr(self._sdk().connected_accounts.get(cuenta_id), "status", "") or "").upper()
        except LectorError:
            raise
        except Exception as exc:
            raise LectorError(f"Composio no pudo consultar la cuenta: {exc}", clasificar_error(str(exc))) from exc


class Medido:
    """Cuenta las llamadas y corta al llegar al tope (respeta cuotas)."""

    def __init__(self, lector, limite: int | None = None):
        self.lector = lector
        self.limite = limite if limite is not None else getattr(settings, "METRICAS_MAX_LLAMADAS", 150)
        self.llamadas = 0

    def ejecutar(self, *args, **kwargs):
        if self.llamadas >= self.limite:
            raise PresupuestoAgotadoError(f"Se alcanzó el tope de {self.limite} llamadas.")
        self.llamadas += 1
        return self.lector.ejecutar(*args, **kwargs)


# ---------------------------------------------------------------------------
# Lectura y parseo
# ---------------------------------------------------------------------------


def _num(valor) -> float | None:
    try:
        return float(valor)
    except (TypeError, ValueError):
        return None


def _fecha_ga4(texto: str) -> dt.date | None:
    try:
        return dt.datetime.strptime(texto, "%Y%m%d").date()
    except (TypeError, ValueError):
        return None


def _filas_ga4(data: dict) -> list[dict]:
    """Filas de un informe de GA4 como dicts nombre->valor. Sin ``rows`` = sin datos."""
    filas = data.get("rows") or []
    if not filas:
        return []
    dims = [h.get("name") for h in (data.get("dimensionHeaders") or [])]
    mets = [h.get("name") for h in (data.get("metricHeaders") or [])]
    if not (dims or mets):
        raise LectorError("GA4 devolvió filas sin encabezados: no se puede interpretar.")
    resultado = []
    for fila in filas:
        reg = {}
        for i, nombre in enumerate(dims):
            valores = fila.get("dimensionValues") or []
            reg[nombre] = (valores[i] or {}).get("value") if i < len(valores) else None
        for j, nombre in enumerate(mets):
            valores = fila.get("metricValues") or []
            reg[nombre] = _num((valores[j] or {}).get("value")) if j < len(valores) else None
        resultado.append(reg)
    return resultado


def _consulta_ga4(lector, con: ConexionMetricas, desde, hasta, dimensiones, metricas, filtro=None) -> list[dict]:
    """Un informe de GA4 completo, paginado con ``offset`` y ``limit``."""
    filas, offset = [], 0
    for _ in range(MAX_PAGINAS_POR_CONSULTA):
        args = {
            "property": con.propiedad_ga4,
            "dateRanges": [{"startDate": desde.isoformat(), "endDate": hasta.isoformat()}],
            "dimensions": [{"name": d} for d in dimensiones],
            "metrics": [{"name": m} for m in metricas],
            "limit": GA4_PAGINA,
            "offset": offset,
        }
        if filtro:
            args["dimensionFilter"] = filtro
        data = lector.ejecutar(
            TOOL_GA4,
            args,
            user_id=con.composio_user_id,
            cuenta_id=con.ga4_cuenta_id,
            version=settings.COMPOSIO_GA4_VERSION,
        )
        pagina = _filas_ga4(data)
        filas.extend(pagina)
        total = data.get("rowCount")
        offset += len(pagina)
        if len(pagina) < GA4_PAGINA or (isinstance(total, int) and offset >= total):
            return filas
    raise LectorError("GA4: demasiadas páginas de resultados; se corta por seguridad.")


def _consulta_gsc(lector, con: ConexionMetricas, desde, hasta, dimensiones) -> tuple[list[dict], dt.date | None]:
    """Una consulta de Search Console completa, paginada con ``start_row``.
    Devuelve las filas y el primer día todavía incompleto que informa la API."""
    filas, inicio, incompleto = [], 0, None
    for _ in range(MAX_PAGINAS_POR_CONSULTA):
        args = {
            "site_url": con.gsc_sitio.strip(),
            "start_date": desde.isoformat(),
            "end_date": hasta.isoformat(),
            "dimensions": dimensiones,
            "row_limit": GSC_PAGINA,
            "start_row": inicio,
            "data_state": "final",
        }
        data = lector.ejecutar(
            TOOL_GSC,
            args,
            user_id=con.composio_user_id,
            cuenta_id=con.gsc_cuenta_id,
            version=settings.COMPOSIO_GSC_VERSION,
        )
        meta = data.get("metadata") or {}
        if meta.get("firstIncompleteDate"):
            with contextlib.suppress(ValueError):
                incompleto = dt.date.fromisoformat(str(meta["firstIncompleteDate"])[:10])
        pagina = data.get("rows") or []  # puede faltar: sin datos, no 0
        filas.extend(pagina)
        inicio += len(pagina)
        if len(pagina) < GSC_PAGINA:
            return filas, incompleto
    raise LectorError("Search Console: demasiadas páginas de resultados; se corta por seguridad.")


def eventos_existentes(lector, con: ConexionMetricas, hasta: dt.date) -> set[str]:
    """Cuáles de los eventos configurados existen en GA4 (aparecen en los últimos 90 días)."""
    if not con.eventos_clave:
        return set()
    filtro = {"filter": {"fieldName": "eventName", "inListFilter": {"values": list(con.eventos_clave)}}}
    filas = _consulta_ga4(
        lector, con, hasta - dt.timedelta(days=DIAS_BUSQUEDA_EVENTOS - 1), hasta, ["eventName"], ["eventCount"], filtro
    )
    return {f["eventName"] for f in filas if f.get("eventName")}


def leer_ga4(
    lector, con: ConexionMetricas, desde: dt.date, hasta: dt.date, existentes: set[str]
) -> tuple[list[Registro], list[Aviso]]:
    """Lee GA4. Devuelve los registros y los avisos (problemas que no impiden guardar el resto)."""
    registros: list[Registro] = []
    avisos: list[Aviso] = []
    dias_con_datos: set[dt.date] = set()

    for f in _consulta_ga4(lector, con, desde, hasta, ["date"], ["sessions", "totalUsers", "engagedSessions"]):
        dia = _fecha_ga4(f.get("date"))
        if dia is None:
            continue
        dias_con_datos.add(dia)
        sesiones, usuarios, enganchadas = f.get("sessions"), f.get("totalUsers"), f.get("engagedSessions")
        registros += [
            ("sessions", "", dia, sesiones),
            ("users", "", dia, usuarios),
            ("engaged_sessions", "", dia, enganchadas),
        ]
        tasa = enganchadas / sesiones if (sesiones and enganchadas is not None) else None
        registros.append(("engagement_rate", "", dia, tasa))

    for f in _consulta_ga4(lector, con, desde, hasta, ["date", "sessionDefaultChannelGroup"], ["sessions"]):
        dia, canal = _fecha_ga4(f.get("date")), f.get("sessionDefaultChannelGroup")
        if dia and canal:
            registros.append(("channel_sessions", canal, dia, f.get("sessions")))

    if con.eventos_clave:
        filtro = {"filter": {"fieldName": "eventName", "inListFilter": {"values": list(con.eventos_clave)}}}
        cuentas = {}
        for f in _consulta_ga4(lector, con, desde, hasta, ["date", "eventName"], ["eventCount"], filtro):
            dia = _fecha_ga4(f.get("date"))
            if dia and f.get("eventName"):
                cuentas[(f["eventName"], dia)] = f.get("eventCount")
        dias = [desde + dt.timedelta(days=i) for i in range((hasta - desde).days + 1)]
        for evento in con.eventos_clave:
            for dia in dias:
                if evento not in existentes:
                    valor = None  # el evento no existe en GA4: sin dato, NO cero
                elif (evento, dia) in cuentas:
                    valor = cuentas[(evento, dia)]
                elif dia in dias_con_datos:
                    valor = 0.0  # existe, ese día hubo tráfico y no se disparó: cero real
                else:
                    valor = None  # ese día GA4 no devolvió nada: sin datos
                registros.append(("key_event", evento, dia, valor))

    # keyEvents va en su PROPIA consulta y la última: si falla, todo lo anterior ya está leído y se
    # guarda igual; solo las conversiones totales quedan «sin dato» (NULL: nunca 0).
    dias = [desde + dt.timedelta(days=i) for i in range((hasta - desde).days + 1)]
    try:
        totales = {}
        for f in _consulta_ga4(lector, con, desde, hasta, ["date"], ["keyEvents"]):
            dia = _fecha_ga4(f.get("date"))
            if dia:
                totales[dia] = f.get("keyEvents")
        for dia in dias:
            # sin fila ese día: 0 solo si ese día hubo tráfico (si no, GA4 no devolvió nada: sin dato)
            valor = totales.get(dia, 0.0 if dia in dias_con_datos else None)
            registros.append(("key_events", "", dia, valor))
    except (LectorError, PresupuestoAgotadoError) as exc:
        tipo = "presupuesto" if isinstance(exc, PresupuestoAgotadoError) else exc.tipo
        avisos.append(
            (tipo, f"No se pudieron leer las conversiones (keyEvents) del {desde:%d/%m} al {hasta:%d/%m}: {exc}")
        )
        registros = [r for r in registros if r[0] != "key_events"]
        registros += [("key_events", "", dia, None) for dia in dias]
    return registros, avisos


def leer_gsc(lector, con: ConexionMetricas, desde: dt.date, hasta: dt.date) -> list[Registro]:
    registros: list[Registro] = []

    def dia_de(fila):
        try:
            return dt.date.fromisoformat((fila.get("keys") or [""])[0][:10])
        except ValueError:
            return None

    filas, incompleto = _consulta_gsc(lector, con, desde, hasta, ["date"])
    tope = hasta
    if incompleto is not None:
        tope = min(tope, incompleto - dt.timedelta(days=1))  # la API avisa qué días aún no son finales
    for f in filas:
        dia = dia_de(f)
        if dia is None or dia > tope:
            continue
        clics, imp = _num(f.get("clicks")), _num(f.get("impressions"))
        registros += [("clicks", "", dia, clics), ("impressions", "", dia, imp)]
        registros.append(("ctr", "", dia, clics / imp if (imp and clics is not None) else None))  # recalculado
        registros.append(("position", "", dia, _num(f.get("position"))))

    if con.max_paginas:
        filas, _ = _consulta_gsc(lector, con, desde, hasta, ["date", "page"])
        por_dia: dict[dt.date, list[dict]] = {}
        for f in filas:
            dia = dia_de(f)
            if dia is not None and dia <= tope and len(f.get("keys") or []) > 1:
                por_dia.setdefault(dia, []).append(f)
        for dia, lista in por_dia.items():
            lista.sort(key=lambda f: _num(f.get("clicks")) or 0, reverse=True)
            for f in lista[: con.max_paginas]:
                url = f["keys"][1][:500]
                clics, imp = _num(f.get("clicks")), _num(f.get("impressions"))
                registros += [("page_clicks", url, dia, clics), ("page_impressions", url, dia, imp)]
                registros.append(("page_ctr", url, dia, clics / imp if (imp and clics is not None) else None))
                registros.append(("page_position", url, dia, _num(f.get("position"))))
    return registros


# ---------------------------------------------------------------------------
# Guardado (idempotente) y paso al semáforo
# ---------------------------------------------------------------------------


@dataclass
class Guardado:
    nuevos: int = 0
    actualizados: int = 0
    nulos: int = 0


def guardar_registros(workspace, fuente: str, registros: list[Registro]) -> Guardado:
    """Guarda los registros. Releer un día REEMPLAZA su valor; un NULL nunca pisa un valor real."""
    resultado = Guardado()
    if not registros:
        return resultado
    fechas = [r[2] for r in registros]
    existentes = {
        (m.metrica, m.dimension, m.fecha): m
        for m in MetricaDiaria.objects.filter(
            workspace=workspace, fuente=fuente, fecha__gte=min(fechas), fecha__lte=max(fechas)
        )
    }
    nuevos, cambiados = [], []
    vistos = set()
    for metrica, dimension, fecha, valor in registros:
        clave = (metrica, dimension, fecha)
        if clave in vistos:
            continue  # la misma clave dos veces en una lectura: vale la primera
        vistos.add(clave)
        actual = existentes.get(clave)
        if actual is None:
            nuevos.append(
                MetricaDiaria(
                    workspace=workspace, fuente=fuente, metrica=metrica, dimension=dimension, fecha=fecha, valor=valor
                )
            )
            resultado.nuevos += 1
            resultado.nulos += valor is None
        elif valor is not None and actual.valor != valor:
            actual.valor = valor
            cambiados.append(actual)
            resultado.actualizados += 1
        # valor None sobre un registro existente: no se toca (no se borra historia real)
    with transaction.atomic():
        MetricaDiaria.objects.bulk_create(nuevos, batch_size=500)
        if cambiados:
            MetricaDiaria.objects.bulk_update(cambiados, ["valor"], batch_size=500)
    return resultado


def partir_metrica(texto: str) -> tuple[str, str]:
    """«key_event@compra» -> («key_event», «compra»); «sessions» -> («sessions», «»)."""
    base, _, dimension = (texto or "").partition("@")
    return base.strip(), dimension.strip()


def sincronizar_indicadores(workspace, fuente: str, desde: dt.date, hasta: dt.date) -> int:
    """Copia a ``PuntoIndicador`` los valores REALES de los indicadores de este cliente
    (el semáforo lee de ahí y no cambia). Nunca copia NULL ni borra puntos."""
    copiados = 0
    for ind in Indicador.objects.filter(workspace=workspace, fuente=fuente).exclude(metrica=""):
        metrica, dimension = partir_metrica(ind.metrica)
        filas = MetricaDiaria.objects.filter(
            workspace=workspace,
            fuente=fuente,
            metrica=metrica,
            dimension=dimension,
            fecha__gte=desde,
            fecha__lte=hasta,
            valor__isnull=False,
        ).values_list("fecha", "valor")
        for fecha, valor in filas:
            PuntoIndicador.objects.update_or_create(indicador=ind, fecha=fecha, defaults={"valor": valor})
            copiados += 1
    return copiados


# ---------------------------------------------------------------------------
# Orquestación por cliente
# ---------------------------------------------------------------------------


@dataclass
class ResultadoFuente:
    fuente: str
    leidos: int = 0
    guardado: Guardado = field(default_factory=Guardado)
    copiados: int = 0
    tramos: int = 0
    error: str = ""
    tipo_error: str = ""
    incompleto: bool = False  # se cortó por tope de llamadas: se sigue en la próxima corrida
    avisos: list[str] = field(default_factory=list)  # algo falló pero el resto se guardó (conversiones de GA4)


def _tramos(desde: dt.date, hasta: dt.date, largo: int = TRAMO_DIAS):
    """Tramos de hasta ``largo`` días, del más reciente al más antiguo."""
    fin = hasta
    while fin >= desde:
        ini = max(desde, fin - dt.timedelta(days=largo - 1))
        yield ini, fin
        fin = ini - dt.timedelta(days=1)


def fin_de_fuente(con: ConexionMetricas, fuente: str, hoy: dt.date) -> dt.date:
    """Último día que se lee: GA4 hasta ayer; Search Console respeta su rezago."""
    return hoy - dt.timedelta(days=1 if fuente == GA4 else max(con.rezago_gsc, 1))


def rango_a_traer(con: ConexionMetricas, fuente: str, hoy: dt.date, *, relleno: bool, dias: int | None = None):
    """Los tramos (más reciente primero) que esta corrida debe leer para una fuente."""
    fin = fin_de_fuente(con, fuente, hoy)
    if relleno:
        objetivo = hoy - dt.timedelta(days=dias or con.dias_relleno)
        cubierto = con.ga4_cubierto_desde if fuente == GA4 else con.gsc_cubierto_desde
        hasta = fin if cubierto is None else cubierto - dt.timedelta(days=1)
        return list(_tramos(objetivo, hasta)) if hasta >= objetivo else []
    n = dias or con.releer_dias
    return [(fin - dt.timedelta(days=n - 1), fin)]


def traer_fuente(
    lector, con: ConexionMetricas, fuente: str, hoy: dt.date, *, relleno: bool, dias: int | None = None
) -> ResultadoFuente:
    res = ResultadoFuente(fuente=fuente)
    tramos = rango_a_traer(con, fuente, hoy, relleno=relleno, dias=dias)
    if not tramos:
        return res
    fin_total = fin_de_fuente(con, fuente, hoy)
    try:
        existentes = eventos_existentes(lector, con, fin_total) if fuente == GA4 else set()
        for desde, hasta in tramos:
            registros, avisos = (
                leer_ga4(lector, con, desde, hasta, existentes)
                if fuente == GA4
                else (leer_gsc(lector, con, desde, hasta), [])
            )
            g = guardar_registros(con.workspace, fuente, registros)
            res.leidos += len(registros)
            res.guardado.nuevos += g.nuevos
            res.guardado.actualizados += g.actualizados
            res.guardado.nulos += g.nulos
            res.copiados += sincronizar_indicadores(con.workspace, fuente, desde, hasta)
            res.tramos += 1
            if relleno:  # progress marker: this tramo is complete
                campo = "ga4_cubierto_desde" if fuente == GA4 else "gsc_cubierto_desde"
                setattr(con, campo, desde)
                con.save(update_fields=[campo])
            detener = False
            for tipo, mensaje in avisos:
                res.avisos.append(mensaje)
                if tipo == "cuota":  # sin cuota no tiene sentido seguir: se corta, pero lo leído ya quedó guardado
                    res.error, res.tipo_error, detener = mensaje, "cuota", True
                elif tipo == "presupuesto":
                    res.incompleto, detener = True, True
            if detener:
                break
    except PresupuestoAgotadoError:
        res.incompleto = True
    except LectorError as exc:
        res.error, res.tipo_error = str(exc), exc.tipo
    return res
