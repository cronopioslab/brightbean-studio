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
