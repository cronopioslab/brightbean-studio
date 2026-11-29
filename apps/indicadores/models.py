"""Cronopios: semáforo de atención por cliente.

Un *indicador* es una métrica que se vigila para un cliente (clics orgánicos,
sesiones, alcance...). Sus valores diarios vienen de la propia base (métricas de
redes) o se cargan/importan (Search Console, GA4, a mano). Un *experimento* es un
cambio que se está probando sobre un indicador. Todo se configura por comando o
en el admin: ningún umbral vive en el código.

El cálculo está en ``servicios.py``; estos modelos solo guardan datos.
"""

import uuid

from django.core.exceptions import ValidationError
from django.db import models


class ConfigSemaforo(models.Model):
    """Ajustes del semáforo por cliente (espacio de trabajo)."""

    workspace = models.OneToOneField("workspaces.Workspace", on_delete=models.CASCADE, related_name="config_semaforo")
    semaforo_completo_al_cliente = models.BooleanField(
        default=False,
        help_text="Si está prendido, el cliente ve el semáforo completo (colores y razones) en su portal. "
        "Apagado: solo ve tendencias en lenguaje positivo y neutro.",
    )

    class Meta:
        db_table = "indicadores_config_semaforo"
        verbose_name = "ajustes del semáforo"
        verbose_name_plural = "ajustes del semáforo"

    def __str__(self):
        return f"Semáforo de {self.workspace_id}"


class Indicador(models.Model):
    class Fuente(models.TextChoices):
        MANUAL = "manual", "Cargado a mano o importado"
        SEARCH_CONSOLE = "search_console", "Search Console"
        GA4 = "ga4", "Google Analytics 4"
        RED = "red", "Métrica de una red social conectada"

    class Sentido(models.TextChoices):
        SUBE = "sube", "Es bueno que suba"
        BAJA = "baja", "Es bueno que baje"

    class Agregacion(models.TextChoices):
        SUMA = "suma", "Suma del período (clics, sesiones...)"
        PROMEDIO = "promedio", "Promedio del período (tasas, posición...)"

    class Comparacion(models.TextChoices):
        ANTERIOR = "anterior", "Contra el período anterior"
        BASE = "base", "Contra la línea base"
        AMBOS = "ambos", "Contra los dos (manda el peor)"

    # Lag, in days, before a source's data is complete. Search Console's last
    # 2-3 days are still being filled in, so reading them would paint false drops.
    REZAGO_POR_FUENTE = {"search_console": 3, "ga4": 1, "red": 1, "manual": 1}

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="indicadores")
    nombre = models.CharField(max_length=100)
    fuente = models.CharField(max_length=20, choices=Fuente.choices, default=Fuente.MANUAL)
    metrica = models.CharField(
        max_length=100, blank=True, default="", help_text="Nombre de la métrica en la fuente (ej. clicks)."
    )
    cuenta = models.ForeignKey(
        "social_accounts.SocialAccount",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Solo para la fuente «red»: de qué cuenta se leen los valores.",
    )
    sentido_bueno = models.CharField(max_length=5, choices=Sentido.choices, default=Sentido.SUBE)
    agregacion = models.CharField(max_length=10, choices=Agregacion.choices, default=Agregacion.SUMA)
    comparacion = models.CharField(max_length=10, choices=Comparacion.choices, default=Comparacion.ANTERIOR)
    ventana_dias = models.PositiveSmallIntegerField(
        default=28, help_text="Largo del período, en días. Se comparan períodos de igual largo."
    )
    rezago_dias = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text="Días que tarda la fuente en tener datos completos. Vacío = el habitual de la fuente (Search Console: 3).",
    )
    umbral_amarillo = models.FloatField(default=10, help_text="% de empeoramiento desde el que es amarillo.")
    umbral_rojo = models.FloatField(default=25, help_text="% de empeoramiento desde el que es rojo.")
    linea_base = models.FloatField(
        null=True,
        blank=True,
        help_text="Valor de referencia para un período del mismo largo que la ventana (suma o promedio, según la agregación).",
    )
    volumen_minimo = models.FloatField(
        default=0,
        help_text="Solo suma: si el período anterior suma menos que esto, no se evalúa (volumen muy chico = falsas alarmas).",
    )
    cobertura_minima = models.FloatField(
        default=0.7, help_text="Fracción mínima de días con datos en cada período (0 a 1)."
    )
    configurado = models.BooleanField(
        default=True, help_text="Apagar si la medición todavía no está configurada: queda gris."
    )
    visible_cliente = models.BooleanField(
        default=True, help_text="Si aparece en las tendencias del portal del cliente."
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "indicadores_indicador"
        verbose_name = "indicador"
        constraints = [models.UniqueConstraint(fields=["workspace", "nombre"], name="uniq_indicador_ws_nombre")]
        ordering = ["nombre"]

    def __str__(self):
        return self.nombre

    @property
    def rezago(self) -> int:
        if self.rezago_dias is not None:
            return self.rezago_dias
        return self.REZAGO_POR_FUENTE.get(self.fuente, 1)

    def clean(self):
        if self.umbral_rojo <= self.umbral_amarillo:
            raise ValidationError("El umbral rojo debe ser mayor que el amarillo.")
        if self.ventana_dias < 1:
            raise ValidationError("La ventana debe ser de al menos 1 día.")
        if not 0 < self.cobertura_minima <= 1:
            raise ValidationError("La cobertura mínima va entre 0 (sin incluir) y 1.")
        if self.cuenta_id and self.cuenta.workspace_id != self.workspace_id:
            raise ValidationError("La cuenta no pertenece a este cliente.")
        if self.fuente == self.Fuente.RED and not (self.cuenta_id and self.metrica):
            raise ValidationError("Una fuente de red necesita la cuenta y el nombre de la métrica.")


class PuntoIndicador(models.Model):
    """Un valor diario de un indicador (fuentes que no son redes conectadas)."""

    indicador = models.ForeignKey(Indicador, on_delete=models.CASCADE, related_name="puntos")
    fecha = models.DateField()
    valor = models.FloatField()

    class Meta:
        db_table = "indicadores_punto"
        constraints = [models.UniqueConstraint(fields=["indicador", "fecha"], name="uniq_punto_indicador_fecha")]
        indexes = [models.Index(fields=["indicador", "fecha"])]

    def __str__(self):
        return f"{self.indicador_id} {self.fecha}: {self.valor}"


class Experimento(models.Model):
    class Estado(models.TextChoices):
        ACTIVO = "activo", "Activo"
        CERRADO = "cerrado", "Cerrado"

    class Resultado(models.TextChoices):
        MEJORO = "mejoro", "Mejoró"
        EMPEORO = "empeoro", "Empeoró"
        SIN_CAMBIO = "sin_cambio", "Sin cambio claro"
        SIN_DATOS = "sin_datos", "Sin datos para medir"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    indicador = models.ForeignKey(Indicador, on_delete=models.CASCADE, related_name="experimentos")
    titulo = models.CharField(max_length=150)
    descripcion = models.TextField(blank=True, default="", help_text="Interna: no se muestra al cliente.")
    fecha_inicio = models.DateField()
    fecha_fin_prevista = models.DateField(null=True, blank=True)
    linea_base = models.FloatField(
        null=True,
        blank=True,
        help_text="Valor del indicador (para una ventana completa) antes del cambio. Vacío = se calcula al crear, si hay datos.",
    )
    estado = models.CharField(max_length=10, choices=Estado.choices, default=Estado.ACTIVO)
    fecha_cierre = models.DateField(null=True, blank=True)
    valor_final = models.FloatField(null=True, blank=True)
    cambio_final_pct = models.FloatField(null=True, blank=True)
    resultado = models.CharField(max_length=12, choices=Resultado.choices, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "indicadores_experimento"
        verbose_name = "experimento"
        ordering = ["-fecha_inicio"]

    def __str__(self):
        return self.titulo

    @property
    def workspace(self):
        return self.indicador.workspace

    def clean(self):
        if self.fecha_fin_prevista and self.fecha_fin_prevista < self.fecha_inicio:
            raise ValidationError("La fecha de fin prevista no puede ser anterior al inicio.")

    def save(self, *args, **kwargs):
        if self._state.adding and self.linea_base is None:
            from . import servicios

            self.linea_base = servicios.linea_base_al_inicio(self.indicador, self.fecha_inicio)
        super().save(*args, **kwargs)


class ConexionMetricas(models.Model):
    """Cronopios: de dónde se traen las métricas de un cliente (GA4 y Search Console,
    vía Composio). Sin secretos: la clave de Composio vive solo en el .env del servidor.

    Todo se configura por base de datos (comando ``configurar_metricas`` o admin).
    ``activo`` empieza apagado: hasta que se prenda, ``traer_metricas`` no toca al cliente.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.OneToOneField("workspaces.Workspace", on_delete=models.CASCADE, related_name="conexion_metricas")
    activo = models.BooleanField(default=False)
    composio_user_id = models.CharField(max_length=128, blank=True, default="")
    ga4_cuenta_id = models.CharField(
        max_length=128, blank=True, default="", help_text="Cuenta conectada en Composio para GA4 (ca_...)."
    )
    gsc_cuenta_id = models.CharField(
        max_length=128, blank=True, default="", help_text="Cuenta conectada en Composio para Search Console (ca_...)."
    )
    ga4_propiedad = models.CharField(
        max_length=64, blank=True, default="", help_text="ID de la propiedad GA4 (123456789 o properties/123456789)."
    )
    gsc_sitio = models.CharField(
        max_length=255, blank=True, default="", help_text="sc-domain:ejemplo.com o la URL exacta, con barra final."
    )
    eventos_clave = models.JSONField(
        default=list, blank=True, help_text="Nombres de los eventos de GA4 que cuentan como conversión."
    )
    max_paginas = models.PositiveSmallIntegerField(
        default=50, help_text="Cuántas páginas por día se guardan de Search Console (las de más clics)."
    )
    releer_dias = models.PositiveSmallIntegerField(
        default=7, help_text="Cada corrida vuelve a leer los últimos N días (los datos se completan después)."
    )
    rezago_gsc = models.PositiveSmallIntegerField(
        default=3, help_text="Días de rezago de Search Console: no se leen los últimos N días."
    )
    dias_relleno = models.PositiveSmallIntegerField(default=90)
    # Backfill progress: the oldest day already covered without gaps from the recent end.
    ga4_cubierto_desde = models.DateField(null=True, blank=True)
    gsc_cubierto_desde = models.DateField(null=True, blank=True)
    ga4_ultima_lectura = models.DateTimeField(null=True, blank=True)
    gsc_ultima_lectura = models.DateTimeField(null=True, blank=True)
    ga4_error = models.TextField(blank=True, default="")
    # Aviso, no error: GA4 se leyó bien pero las conversiones (keyEvents) no; quedan «sin dato».
    ga4_aviso = models.TextField(blank=True, default="")
    gsc_error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "indicadores_conexion_metricas"
        verbose_name = "conexión de métricas"
        verbose_name_plural = "conexiones de métricas"

    def __str__(self):
        return f"Métricas de {self.workspace_id} (activo={self.activo})"

    @property
    def propiedad_ga4(self) -> str:
        """The property in the form the tool wants: ``properties/N``."""
        valor = self.ga4_propiedad.strip()
        if not valor:
            return ""
        return valor if valor.startswith("properties/") else f"properties/{valor}"

    @property
    def ga4_lista(self) -> bool:
        return bool(self.propiedad_ga4 and self.ga4_cuenta_id)

    @property
    def gsc_lista(self) -> bool:
        return bool(self.gsc_sitio.strip() and self.gsc_cuenta_id)

    def clean(self):
        if self.ga4_propiedad and not self.propiedad_ga4.removeprefix("properties/").isdigit():
            raise ValidationError("La propiedad de GA4 debe ser numérica (123456789 o properties/123456789).")
        if self.gsc_sitio and not (
            self.gsc_sitio.startswith("sc-domain:") or self.gsc_sitio.startswith(("http://", "https://"))
        ):
            raise ValidationError("El sitio de Search Console debe ser sc-domain:ejemplo.com o una URL con http(s)://.")
        if not isinstance(self.eventos_clave, list) or not all(
            isinstance(e, str) and e.strip() for e in self.eventos_clave
        ):
            raise ValidationError("Los eventos clave son una lista de nombres.")


class MetricaDiaria(models.Model):
    """Una métrica diaria leída de GA4 o Search Console, tal como vino.

    ``valor`` NULL significa «sin dato» (por ejemplo, un evento que no existe en
    GA4): no es lo mismo que 0, que es un cero medido. Los desgloses (canal, evento,
    página) usan ``dimension``. Lo que alimenta el semáforo se copia a
    ``PuntoIndicador`` (solo valores reales) para los indicadores configurados.
    """

    class Fuente(models.TextChoices):
        GA4 = "ga4", "Google Analytics 4"
        SEARCH_CONSOLE = "search_console", "Search Console"

    id = models.BigAutoField(primary_key=True)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="metricas_diarias")
    fuente = models.CharField(max_length=20, choices=Fuente.choices)
    metrica = models.CharField(max_length=40)
    dimension = models.CharField(max_length=500, blank=True, default="")
    fecha = models.DateField()
    valor = models.FloatField(null=True, blank=True)
    actualizado = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "indicadores_metrica_diaria"
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "fuente", "metrica", "dimension", "fecha"], name="uniq_metrica_diaria"
            )
        ]
        indexes = [models.Index(fields=["workspace", "fuente", "metrica", "fecha"])]

    def __str__(self):
        return f"{self.fuente}/{self.metrica}[{self.dimension}] {self.fecha}: {self.valor}"
