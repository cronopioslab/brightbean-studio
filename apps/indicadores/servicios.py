"""Cronopios: cálculo del semáforo de atención.

Una sola función pública decide el color de un indicador: ``evaluar``. Todo lo
demás (vista interna, vista del cliente, comandos) la usa; no hay otra lógica de
colores. Reglas, en el orden en que se aplican:

1. Sin configurar, sin datos, datos incompletos, todo en 0 o volumen muy chico
   -> GRIS, con la razón. Gris nunca se convierte en verde ni en rojo.
2. Se comparan DOS períodos de igual largo (``ventana_dias``). El período actual
   termina ``rezago`` días antes de hoy (Search Console: 3), así que los últimos
   días, todavía incompletos, no cuentan y no pintan un rojo falso.
3. Se mide cuánto *empeoró* (según el sentido bueno del indicador) contra el
   período anterior, contra la línea base, o contra los dos (manda el peor).
   Pasa el umbral rojo -> ROJO; pasa el amarillo -> AMARILLO; si no, VERDE.
4. Con un experimento activo sobre el indicador: AMARILLO, salvo que la caída
   pase el umbral rojo (contra el período anterior o contra la línea del
   experimento): ahí gana el ROJO, con la nota «caída durante experimento».
"""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from django.utils import timezone

from .models import Experimento, Indicador, PuntoIndicador

ROJO, AMARILLO, VERDE, GRIS = "rojo", "amarillo", "verde", "gris"
# Más urgente primero. Gris va antes que verde: pide revisar la configuración.
ORDEN = {ROJO: 0, AMARILLO: 1, GRIS: 2, VERDE: 3}
NOTA_CAIDA_EN_EXPERIMENTO = "caída durante experimento"
DIAS_CERRADO_VISIBLE = 45


@dataclass
class Ventana:
    inicio: dt.date
    fin: dt.date
    dias_totales: int
    dias_con_datos: int = 0
    suma_cruda: float = 0.0
    valor: float | None = None  # ya normalizado a una ventana completa


@dataclass
class Evaluacion:
    indicador: Indicador
    hoy: dt.date
    fin: dt.date
    color: str = GRIS
    razon: str = ""
    valor_actual: float | None = None
    valor_anterior: float | None = None
    cambio_pct: float | None = None  # contra el período anterior
    cambio_base_pct: float | None = None  # contra la línea base
    cambio_exp_pct: float | None = None  # contra la línea del experimento activo
    deterioro: float | None = None  # % que empeoró (positivo = peor); None si no se pudo medir
    cambio_ref: float | None = None  # el cambio con el que se decidió el color
    referencia: str = ""  # contra qué se comparó ("los 28 días anteriores", "la línea base")
    nota: str = ""
    experimento: Experimento | None = None
    experimento_cerrado: Experimento | None = None
    extra: dict = field(default_factory=dict)

    @property
    def orden(self):
        return (
            ORDEN[self.color],
            -(self.deterioro if self.deterioro is not None else -1e9),
            self.indicador.nombre.lower(),
        )


# ---------------------------------------------------------------------------
# Datos
# ---------------------------------------------------------------------------


def hoy_del_cliente(workspace) -> dt.date:
    try:
        tz = ZoneInfo(workspace.effective_timezone or "UTC")
    except Exception:
        tz = ZoneInfo("UTC")
    return timezone.now().astimezone(tz).date()


def _serie(indicador: Indicador, desde: dt.date, hasta: dt.date) -> dict[dt.date, float]:
    """Valores diarios del indicador en [desde, hasta]. Nunca cruza de cliente."""
    if indicador.fuente == Indicador.Fuente.RED:
        cuenta = indicador.cuenta
        if cuenta is None or cuenta.workspace_id != indicador.workspace_id or not indicador.metrica:
            return {}
        from apps.analytics.models import AccountInsightsSnapshot

        filas = AccountInsightsSnapshot.objects.filter(
            social_account=cuenta, metric_key=indicador.metrica, date__gte=desde, date__lte=hasta
        ).values_list("date", "value")
    else:
        filas = PuntoIndicador.objects.filter(indicador=indicador, fecha__gte=desde, fecha__lte=hasta).values_list(
            "fecha", "valor"
        )
    return dict(filas)


def _ventana(indicador: Indicador, fin: dt.date, n: int) -> Ventana:
    inicio = fin - dt.timedelta(days=n - 1)
    serie = _serie(indicador, inicio, fin)
    v = Ventana(
        inicio=inicio, fin=fin, dias_totales=n, dias_con_datos=len(serie), suma_cruda=float(sum(serie.values()))
    )
    if v.dias_con_datos:
        if indicador.agregacion == Indicador.Agregacion.SUMA:
            # With partial coverage, scale to a full window so a missing day is
            # not read as a drop.
            v.valor = v.suma_cruda * n / v.dias_con_datos
        else:
            v.valor = v.suma_cruda / v.dias_con_datos
    return v


def _dias_minimos(indicador: Indicador) -> int:
    return max(1, math.ceil(indicador.cobertura_minima * indicador.ventana_dias))


def linea_base_al_inicio(indicador: Indicador, fecha_inicio: dt.date) -> float | None:
    """Valor de una ventana completa terminada el día antes del experimento."""
    v = _ventana(indicador, fecha_inicio - dt.timedelta(days=1), indicador.ventana_dias)
    return v.valor if v.dias_con_datos >= _dias_minimos(indicador) else None


# ---------------------------------------------------------------------------
# Texto
# ---------------------------------------------------------------------------


def fmt(valor: float | None) -> str:
    if valor is None:
        return "—"
    if abs(valor) >= 100:
        return f"{valor:,.0f}".replace(",", ".")
    return f"{valor:,.1f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _pct(actual: float, referencia: float) -> float:
    return (actual - referencia) / abs(referencia) * 100


def _frase(cambio: float, referencia: str) -> str:
    if abs(cambio) < 0.5:
        return f"Sin cambios frente a {referencia}"
    verbo = "Subió" if cambio > 0 else "Bajó"
    return f"{verbo} {abs(cambio):.0f}% frente a {referencia}"


def _gris(ev: Evaluacion, razon: str) -> Evaluacion:
    ev.color, ev.razon, ev.deterioro = GRIS, razon, None
    return ev


# ---------------------------------------------------------------------------
# El cálculo
# ---------------------------------------------------------------------------


def experimento_activo(indicador: Indicador, hoy: dt.date) -> Experimento | None:
    return (
        Experimento.objects.filter(indicador=indicador, estado=Experimento.Estado.ACTIVO, fecha_inicio__lte=hoy)
        .order_by("fecha_inicio")
        .first()
    )


def evaluar(indicador: Indicador, hoy: dt.date | None = None) -> Evaluacion:
    hoy = hoy or hoy_del_cliente(indicador.workspace)
    exp = experimento_activo(indicador, hoy)
    return _aplicar_experimento(_evaluar_base(indicador, hoy), exp, hoy)


def _evaluar_base(ind: Indicador, hoy: dt.date) -> Evaluacion:
    n = ind.ventana_dias
    # Today is never complete; a lagging source is further behind.
    fin = hoy - dt.timedelta(days=max(ind.rezago, 1))
    ev = Evaluacion(indicador=ind, hoy=hoy, fin=fin)

    if not ind.configurado:
        return _gris(ev, "Todavía no está configurado: no se evalúa.")
    if ind.fuente == Indicador.Fuente.RED and (
        ind.cuenta is None or ind.cuenta.workspace_id != ind.workspace_id or not ind.metrica
    ):
        return _gris(ev, "La cuenta o la métrica de este indicador no está bien configurada: no se evalúa.")

    act = _ventana(ind, fin, n)
    prev = _ventana(ind, fin - dt.timedelta(days=n), n)
    ev.valor_actual, ev.valor_anterior = act.valor, prev.valor

    if act.dias_con_datos == 0 and prev.dias_con_datos == 0:
        return _gris(ev, "Sin datos todavía.")
    minimo = _dias_minimos(ind)
    if act.dias_con_datos < minimo or prev.dias_con_datos < minimo:
        lag = f" La fuente tarda unos {ind.rezago} días en completar sus datos." if ind.rezago > 1 else ""
        return _gris(
            ev,
            f"Datos incompletos: {act.dias_con_datos} de {n} días en el período actual y {prev.dias_con_datos} de {n} en el "
            f"anterior (mínimo {minimo}). No se evalúa para no dar una falsa alarma.{lag}",
        )
    if act.suma_cruda == 0 and prev.suma_cruda == 0:
        return _gris(
            ev, "En 0 en los dos períodos: probablemente la medición no está configurada, no es una caída real."
        )
    if prev.valor == 0:
        return _gris(ev, "El período anterior fue 0: no hay con qué comparar.")
    if ind.agregacion == Indicador.Agregacion.SUMA and ind.volumen_minimo and prev.valor < ind.volumen_minimo:
        return _gris(
            ev,
            f"Volumen muy chico: {fmt(prev.valor)} en los {n} días anteriores (mínimo {fmt(ind.volumen_minimo)}). "
            "Con tan pocos datos un cambio no significa nada.",
        )

    signo = 1 if ind.sentido_bueno == Indicador.Sentido.SUBE else -1
    ev.cambio_pct = _pct(act.valor, prev.valor)
    det_prev = -signo * ev.cambio_pct
    tiene_base = ind.linea_base not in (None, 0)
    det_base = None
    if tiene_base:
        ev.cambio_base_pct = _pct(act.valor, ind.linea_base)
        det_base = -signo * ev.cambio_base_pct

    if ind.comparacion == Indicador.Comparacion.BASE:
        if not tiene_base:
            return _gris(ev, "Falta la línea base: este indicador se compara contra ella.")
        det, cambio, referencia = det_base, ev.cambio_base_pct, "la línea base"
    elif ind.comparacion == Indicador.Comparacion.AMBOS and tiene_base and det_base > det_prev:
        det, cambio, referencia = det_base, ev.cambio_base_pct, "la línea base"
    else:
        det, cambio, referencia = det_prev, ev.cambio_pct, f"los {n} días anteriores"

    ev.deterioro, ev.cambio_ref, ev.referencia = det, cambio, referencia
    frase = _frase(cambio, referencia)
    if det >= ind.umbral_rojo:
        ev.color, ev.razon = ROJO, f"{frase}; pasa el umbral rojo ({ind.umbral_rojo:g}%)."
    elif det >= ind.umbral_amarillo:
        ev.color, ev.razon = AMARILLO, f"{frase}; pasa el umbral amarillo ({ind.umbral_amarillo:g}%)."
    else:
        ev.color, ev.razon = VERDE, f"{frase}; dentro de lo esperado."
    return ev


def _aplicar_experimento(ev: Evaluacion, exp: Experimento | None, hoy: dt.date) -> Evaluacion:
    if exp is None:
        return ev
    ind = ev.indicador
    ev.experimento = exp
    vencido = bool(exp.fecha_fin_prevista and exp.fecha_fin_prevista < hoy)
    cierre = " Ya pasó la fecha prevista: conviene cerrarlo." if vencido else ""

    if ev.color == GRIS:
        ev.nota = f"Hay un experimento activo: «{exp.titulo}»."
        return ev

    signo = 1 if ind.sentido_bueno == Indicador.Sentido.SUBE else -1
    det_exp = None
    if exp.linea_base not in (None, 0) and ev.valor_actual is not None:
        ev.cambio_exp_pct = _pct(ev.valor_actual, exp.linea_base)
        det_exp = -signo * ev.cambio_exp_pct

    # A drop past the red threshold wins over the experiment, measured against
    # the previous period or against the experiment's own starting line.
    candidatos = [(ev.deterioro, ev.cambio_ref, ev.referencia)]
    if det_exp is not None:
        candidatos.append((det_exp, ev.cambio_exp_pct, "el punto de partida del experimento"))
    peor = max(candidatos, key=lambda c: c[0])
    if peor[0] >= ind.umbral_rojo:
        ev.color = ROJO
        ev.deterioro = max(ev.deterioro, peor[0])
        ev.nota = NOTA_CAIDA_EN_EXPERIMENTO
        ev.razon = (
            f"Caída durante experimento «{exp.titulo}»: {_frase(peor[1], peor[2]).lower()}; "
            f"pasa el umbral rojo ({ind.umbral_rojo:g}%).{cierre}"
        )
        return ev

    ev.color = AMARILLO
    ev.nota = f"Experimento activo: «{exp.titulo}»."
    ev.razon = f"Experimento activo: «{exp.titulo}» (desde el {exp.fecha_inicio:%d/%m}); mientras dure se muestra en amarillo. {ev.razon}{cierre}"
    return ev


def evaluar_workspace(workspace, hoy: dt.date | None = None) -> list[Evaluacion]:
    """Todos los indicadores de UN cliente, de lo más urgente a lo menos."""
    hoy = hoy or hoy_del_cliente(workspace)
    indicadores = list(Indicador.objects.filter(workspace=workspace).select_related("cuenta", "workspace"))
    cerrados = {}
    desde = hoy - dt.timedelta(days=DIAS_CERRADO_VISIBLE)
    for exp in Experimento.objects.filter(
        indicador__workspace=workspace, estado=Experimento.Estado.CERRADO, fecha_cierre__gte=desde
    ).order_by("fecha_cierre"):
        cerrados[exp.indicador_id] = exp
    resultado = []
    for ind in indicadores:
        ev = evaluar(ind, hoy)
        ev.experimento_cerrado = cerrados.get(ind.id)
        resultado.append(ev)
    return sorted(resultado, key=lambda e: e.orden)


# ---------------------------------------------------------------------------
# Cierre de un experimento
# ---------------------------------------------------------------------------


def cerrar_experimento(exp: Experimento, hoy: dt.date | None = None) -> Experimento:
    """Cierra el experimento y guarda su resultado contra la línea base."""
    ind = exp.indicador
    hoy = hoy or hoy_del_cliente(ind.workspace)
    fin = hoy - dt.timedelta(days=max(ind.rezago, 1))
    v = _ventana(ind, fin, ind.ventana_dias)
    exp.estado = Experimento.Estado.CERRADO
    exp.fecha_cierre = hoy
    if v.dias_con_datos < _dias_minimos(ind) or v.valor is None:
        exp.valor_final, exp.cambio_final_pct, exp.resultado = None, None, Experimento.Resultado.SIN_DATOS
    else:
        exp.valor_final = v.valor
        if exp.linea_base in (None, 0):
            exp.cambio_final_pct, exp.resultado = None, Experimento.Resultado.SIN_DATOS
        else:
            exp.cambio_final_pct = _pct(v.valor, exp.linea_base)
            signo = 1 if ind.sentido_bueno == Indicador.Sentido.SUBE else -1
            mejora = signo * exp.cambio_final_pct
            if mejora >= ind.umbral_amarillo:
                exp.resultado = Experimento.Resultado.MEJORO
            elif mejora <= -ind.umbral_amarillo:
                exp.resultado = Experimento.Resultado.EMPEORO
            else:
                exp.resultado = Experimento.Resultado.SIN_CAMBIO
    exp.save()
    return exp


def texto_resultado(exp: Experimento) -> str:
    """Resultado de un experimento cerrado, contra su línea base (uso interno)."""
    if exp.estado != Experimento.Estado.CERRADO:
        return ""
    ind = exp.indicador
    if exp.resultado == Experimento.Resultado.SIN_DATOS or exp.cambio_final_pct is None:
        return "Cerrado sin datos suficientes (o sin línea base) para medir el resultado."
    verbo = {"mejoro": "mejoró", "empeoro": "empeoró", "sin_cambio": "no cambió de forma clara"}[exp.resultado]
    cambio = abs(exp.cambio_final_pct)
    txt = f"Resultado: el indicador {verbo}"
    if exp.resultado != "sin_cambio":
        txt += f" (cambió {cambio:.0f}%)"
    txt += f" frente a la línea base: {fmt(exp.linea_base)} → {fmt(exp.valor_final)}."
    duracion = (exp.fecha_cierre - exp.fecha_inicio).days if exp.fecha_cierre else None
    if duracion is not None and duracion < ind.ventana_dias:
        txt += f" Ojo: duró {duracion} días, menos que la ventana de {ind.ventana_dias}; el valor final mezcla días anteriores al cambio."
    return txt


# ---------------------------------------------------------------------------
# Vista del cliente: tendencias en lenguaje positivo y neutro
# ---------------------------------------------------------------------------

_TEXTO_COLOR_CLIENTE = {
    VERDE: "Va por buen camino",
    AMARILLO: "Lo estamos siguiendo de cerca",
    ROJO: "Estamos trabajando en este punto",
    GRIS: "Estamos reuniendo datos",
}


def vista_cliente(ev: Evaluacion, *, completo: bool) -> dict:
    """Lo que ve el cliente de un indicador. Sin rojos alarmantes: el color solo
    aparece (con su razón) si el cliente tiene prendido el semáforo completo."""
    ind = ev.indicador
    signo = 1 if ind.sentido_bueno == Indicador.Sentido.SUBE else -1
    cambio = ev.cambio_pct
    if cambio is None:
        tendencia, flecha = "sin_datos", "·"
    elif abs(cambio) < 0.5:
        tendencia, flecha = "estable", "→"
    else:
        tendencia, flecha = ("mejora" if signo * cambio > 0 else "baja"), ("↗" if cambio > 0 else "↘")

    if ev.experimento is not None:
        mensaje = f"Estamos probando un cambio: {ev.experimento.titulo}. Te contamos qué resulta."
    elif ev.color == GRIS:
        mensaje = _TEXTO_COLOR_CLIENTE[GRIS]
    elif tendencia == "mejora":
        mensaje = "Viene mejorando frente al período anterior."
    elif tendencia == "estable":
        mensaje = "Se mantiene estable."
    elif ev.color == VERDE:
        mensaje = "Dentro de lo esperado."
    else:
        mensaje = _TEXTO_COLOR_CLIENTE[ev.color]

    datos = {
        "nombre": ind.nombre,
        "valor": fmt(ev.valor_actual),
        "flecha": flecha,
        "tendencia": tendencia,
        "cambio_texto": "" if cambio is None else f"{cambio:+.0f}% frente al período anterior".replace(".", ","),
        "mensaje": mensaje,
        "cerrado": cerrado_para_cliente(ev.experimento_cerrado),
        "color": None,
        "razon": "",
    }
    if completo:
        datos["color"], datos["razon"] = ev.color, ev.razon
    return datos


def cerrado_para_cliente(exp: Experimento | None) -> str:
    if exp is None:
        return ""
    if exp.resultado == Experimento.Resultado.MEJORO:
        return f"Resultado de «{exp.titulo}»: mejoró frente al punto de partida."
    if exp.resultado == Experimento.Resultado.EMPEORO:
        return f"Resultado de «{exp.titulo}»: aprendimos que no funcionó como esperábamos y lo vamos a ajustar."
    if exp.resultado == Experimento.Resultado.SIN_CAMBIO:
        return f"Resultado de «{exp.titulo}»: sin un cambio claro; seguimos afinando."
    return ""
