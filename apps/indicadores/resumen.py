"""Cronopios: resúmenes de métricas por cliente para la pestaña «Métricas».

Lee SOLO ``MetricaDiaria`` de un cliente (nunca mezcla clientes) y agrega con las
mismas reglas que el semáforo: períodos de igual largo, el último día que se mira
respeta el rezago de la fuente, y si faltan datos se dice «reuniendo datos», no se
muestra un número engañoso.

* Sumas (sesiones, clics, impresiones, eventos): se normalizan a un período completo
  si faltan algunos días (con cobertura mínima).
* CTR = clics / impresiones del período (nunca el promedio de CTR diarios).
* Interacción = sesiones con interacción / sesiones.
* Posición = promedio ponderado por impresiones.
* Un 0 medido es 0; «sin dato» (NULL / no hay filas) es «sin datos».
"""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field

from .conector import GA4, GSC, fin_de_fuente
from .models import ConexionMetricas, MetricaDiaria
from .servicios import fmt, hoy_del_cliente

COBERTURA_MINIMA = 0.7
VENTANA = 28


@dataclass
class Fila:
    etiqueta: str
    clave: str
    valor: float | None = None
    anterior: float | None = None
    cambio_pct: float | None = None
    estado: str = "sin_datos"  # ok | reuniendo | sin_datos
    formato: str = "entero"  # entero | porcentaje | posicion | decimal
    mejor: str = "sube"
    nota: str = ""

    @property
    def valor_texto(self) -> str:
        if self.valor is None:
            return "—"
        if self.formato == "porcentaje":
            return f"{self.valor * 100:.1f}%".replace(".", ",")
        return fmt(self.valor)

    @property
    def tendencia(self) -> str:
        """Texto neutro para mostrar al cliente: sin alarmas, sin rojos."""
        if self.estado == "reuniendo":
            return "Estamos reuniendo datos"
        if self.estado == "sin_datos" or self.cambio_pct is None:
            return "Sin datos todavía"
        c = self.cambio_pct
        if abs(c) < 1:
            return "Se mantiene estable"
        if self.formato == "posicion":
            return "Mejoró su posición promedio" if c < 0 else "Quedó algo más abajo en promedio"
        return f"{'Subió' if c > 0 else 'Bajó'} {abs(c):.0f}% frente al período anterior"

    @property
    def flecha(self) -> str:
        if self.estado != "ok" or self.cambio_pct is None or abs(self.cambio_pct) < 1:
            return "→" if self.estado == "ok" and self.cambio_pct is not None else "·"
        return "↗" if self.cambio_pct > 0 else "↘"


@dataclass
class ResumenFuente:
    fuente: str
    configurada: bool = False
    fin: dt.date | None = None
    filas: list[Fila] = field(default_factory=list)
    desglose: list[Fila] = field(default_factory=list)  # canales (GA4)
    eventos: list[Fila] = field(default_factory=list)  # eventos clave (GA4)
    paginas: list[Fila] = field(default_factory=list)  # solo vista interna (GSC)


def _serie(ws, fuente, metrica, dimension, desde, hasta) -> dict[dt.date, float]:
    qs = MetricaDiaria.objects.filter(
        workspace=ws,
        fuente=fuente,
        metrica=metrica,
        dimension=dimension,
        fecha__gte=desde,
        fecha__lte=hasta,
        valor__isnull=False,
    )
    return dict(qs.values_list("fecha", "valor"))


def _ventanas(fin: dt.date, n: int = VENTANA):
    actual = (fin - dt.timedelta(days=n - 1), fin)
    anterior = (actual[0] - dt.timedelta(days=n), actual[0] - dt.timedelta(days=1))
    return actual, anterior


def _cobertura_ok(dias: int, n: int = VENTANA) -> bool:
    return dias >= max(1, math.ceil(COBERTURA_MINIMA * n))


def _pct(a, b):
    return None if (a is None or not b) else (a - b) / abs(b) * 100


def _suma(serie: dict, n: int = VENTANA):
    return (sum(serie.values()) * n / len(serie)) if serie else None


def _fila_simple(
    ws, fuente, clave, etiqueta, fin, *, agregacion="suma", formato="entero", mejor="sube", dimension=""
) -> Fila:
    fila = Fila(etiqueta=etiqueta, clave=clave, formato=formato, mejor=mejor)
    (a0, a1), (p0, p1) = _ventanas(fin)
    act, ant = _serie(ws, fuente, clave, dimension, a0, a1), _serie(ws, fuente, clave, dimension, p0, p1)
    if not act and not ant:
        return fila
    if not (_cobertura_ok(len(act)) and _cobertura_ok(len(ant))):
        fila.estado = "reuniendo"
        return fila
    f = _suma if agregacion == "suma" else (lambda s: sum(s.values()) / len(s))
    fila.valor, fila.anterior = f(act), f(ant)
    fila.cambio_pct = _pct(fila.valor, fila.anterior)
    fila.estado = "ok"
    return fila


def _fila_ratio(ws, fuente, clave, etiqueta, fin, num, den, *, formato) -> Fila:
    """Cociente de dos sumas del período (CTR, interacción): nunca promedio de diarios."""
    fila = Fila(etiqueta=etiqueta, clave=clave, formato=formato)
    (a0, a1), (p0, p1) = _ventanas(fin)

    def razon(d0, d1):
        n_, d_ = _serie(ws, fuente, num, "", d0, d1), _serie(ws, fuente, den, "", d0, d1)
        dias = n_.keys() & d_.keys()
        if not _cobertura_ok(len(dias)):
            return None, len(dias)
        s_den = sum(d_[d] for d in dias)
        return (sum(n_[d] for d in dias) / s_den if s_den else None), len(dias)

    act, dias_a = razon(a0, a1)
    ant, dias_p = razon(p0, p1)
    if dias_a == 0 and dias_p == 0:
        return fila
    if act is None or ant is None:
        fila.estado = "reuniendo"
        return fila
    fila.valor, fila.anterior, fila.cambio_pct, fila.estado = act, ant, _pct(act, ant), "ok"
    return fila


def _fila_posicion(ws, fin) -> Fila:
    """Posición promedio ponderada por impresiones del período."""
    fila = Fila(etiqueta="Posición promedio en Google", clave="position", formato="posicion", mejor="baja")
    (a0, a1), (p0, p1) = _ventanas(fin)

    def pond(d0, d1):
        pos, imp = _serie(ws, GSC, "position", "", d0, d1), _serie(ws, GSC, "impressions", "", d0, d1)
        dias = pos.keys() & imp.keys()
        if not _cobertura_ok(len(dias)):
            return None, len(dias)
        total = sum(imp[d] for d in dias)
        return (sum(pos[d] * imp[d] for d in dias) / total if total else None), len(dias)

    act, da = pond(a0, a1)
    ant, dp = pond(p0, p1)
    if da == 0 and dp == 0:
        return fila
    if act is None or ant is None:
        fila.estado = "reuniendo"
        return fila
    fila.valor, fila.anterior, fila.cambio_pct, fila.estado = act, ant, _pct(act, ant), "ok"
    return fila


def _dimensiones(ws, fuente, metrica, desde, hasta) -> list[str]:
    return list(
        MetricaDiaria.objects.filter(workspace=ws, fuente=fuente, metrica=metrica, fecha__gte=desde, fecha__lte=hasta)
        .exclude(dimension="")
        .values_list("dimension", flat=True)
        .distinct()
    )


def _conversiones(ws, con: ConexionMetricas, fin: dt.date) -> Fila:
    fila = _fila_simple(ws, GA4, "key_events", "Conversiones (eventos clave en total)", fin)
    if fila.estado == "sin_datos" and con.ga4_aviso:
        fila.nota = "No se pudieron leer las conversiones: " + con.ga4_aviso
    return fila


def resumen_ga4(ws, con: ConexionMetricas, hoy: dt.date) -> ResumenFuente:
    res = ResumenFuente(fuente=GA4, configurada=con.ga4_lista, fin=fin_de_fuente(con, GA4, hoy))
    if not res.configurada:
        return res
    fin = res.fin
    res.filas = [
        _fila_simple(ws, GA4, "sessions", "Visitas al sitio (sesiones)", fin),
        _fila_simple(ws, GA4, "users", "Personas por día (promedio)", fin, agregacion="promedio"),
        _fila_ratio(
            ws,
            GA4,
            "engagement_rate",
            "Visitas con interacción",
            fin,
            "engaged_sessions",
            "sessions",
            formato="porcentaje",
        ),
        _conversiones(ws, con, fin),
    ]
    (a0, a1), _ = _ventanas(fin)
    canales = [
        _fila_simple(ws, GA4, "channel_sessions", canal, fin, dimension=canal)
        for canal in _dimensiones(ws, GA4, "channel_sessions", a0, a1)
    ]
    res.desglose = sorted((c for c in canales if c.valor is not None), key=lambda f: -f.valor)[:6]
    for evento in con.eventos_clave:
        fila = _fila_simple(ws, GA4, "key_event", evento, fin, dimension=evento)
        if fila.estado == "sin_datos":
            fila.nota = "Este evento no existe en GA4 o todavía no tiene datos."
        res.eventos.append(fila)
    return res


def resumen_gsc(ws, con: ConexionMetricas, hoy: dt.date, *, paginas: bool = False) -> ResumenFuente:
    res = ResumenFuente(fuente=GSC, configurada=con.gsc_lista, fin=fin_de_fuente(con, GSC, hoy))
    if not res.configurada:
        return res
    fin = res.fin
    res.filas = [
        _fila_simple(ws, GSC, "clicks", "Clics desde Google", fin),
        _fila_simple(ws, GSC, "impressions", "Veces que apareciste en Google", fin),
        _fila_ratio(ws, GSC, "ctr", "Porcentaje de clics (CTR)", fin, "clicks", "impressions", formato="porcentaje"),
        _fila_posicion(ws, fin),
    ]
    if paginas:
        (a0, a1), _ = _ventanas(fin)
        filas = [
            _fila_simple(ws, GSC, "page_clicks", url, fin, dimension=url)
            for url in _dimensiones(ws, GSC, "page_clicks", a0, a1)
        ]
        res.paginas = sorted((f for f in filas if f.valor is not None), key=lambda f: -f.valor)[:20]
    return res


def resumen_workspace(ws, hoy: dt.date | None = None, *, paginas: bool = False) -> dict:
    """Todo lo que muestra la pestaña Métricas de UN cliente."""
    hoy = hoy or hoy_del_cliente(ws)
    con = ConexionMetricas.objects.filter(workspace=ws).first()
    if con is None:
        return {"conexion": None, "ga4": None, "gsc": None, "hay_datos": False, "hoy": hoy}
    ga4, gsc = resumen_ga4(ws, con, hoy), resumen_gsc(ws, con, hoy, paginas=paginas)
    todas = [*ga4.filas, *ga4.desglose, *ga4.eventos, *gsc.filas]
    return {
        "conexion": con,
        "ga4": ga4,
        "gsc": gsc,
        "hay_datos": any(f.estado == "ok" for f in todas),
        "hoy": hoy,
    }
