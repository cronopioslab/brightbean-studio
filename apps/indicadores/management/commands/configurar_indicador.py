"""Cronopios: crea o actualiza un indicador del semáforo de un cliente.

    python manage.py configurar_indicador --espacio "Cliente" --nombre "Clics orgánicos" \
        --fuente search_console --metrica clicks --sentido sube --amarillo 10 --rojo 25 --base 4200

Solo cambia lo que se indica; lo demás queda como estaba (o con su valor por defecto
si es nuevo). Sin tocar código: los umbrales viven en la base de datos.
"""

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from apps.indicadores.models import Indicador
from apps.indicadores.util import resolver_espacio
from apps.social_accounts.models import SocialAccount


def _si_no(valor):
    return {"si": True, "no": False}[valor]


class Command(BaseCommand):
    help = "Crea o actualiza un indicador del semáforo de atención de un cliente."

    def add_arguments(self, p):
        p.add_argument("--espacio", required=True)
        p.add_argument("--nombre", required=True)
        p.add_argument("--fuente", choices=[c for c, _ in Indicador.Fuente.choices])
        p.add_argument("--metrica")
        p.add_argument("--cuenta", help="Id de la cuenta (solo fuente red).")
        p.add_argument("--sentido", choices=["sube", "baja"], help="Cuál es el sentido bueno.")
        p.add_argument("--agregacion", choices=["suma", "promedio"])
        p.add_argument("--comparacion", choices=["anterior", "base", "ambos"])
        p.add_argument("--ventana", type=int, help="Días del período (por defecto 28).")
        p.add_argument("--rezago", type=int, help="Días de rezago de la fuente (Search Console: 3 por defecto).")
        p.add_argument("--amarillo", type=float, help="%% de empeoramiento para amarillo.")
        p.add_argument("--rojo", type=float, help="%% de empeoramiento para rojo.")
        p.add_argument("--base", type=float, help="Línea base (valor de una ventana completa).")
        p.add_argument("--volumen-minimo", type=float)
        p.add_argument("--cobertura", type=float, help="Fracción mínima de días con datos (0 a 1).")
        p.add_argument(
            "--configurado",
            choices=["si", "no"],
            help="«no» deja el indicador en gris hasta que se configure la medición.",
        )
        p.add_argument("--visible-cliente", choices=["si", "no"])

    def handle(self, *args, **o):
        ws = resolver_espacio(o["espacio"])
        ind = Indicador.objects.filter(workspace=ws, nombre__iexact=o["nombre"]).first()
        nuevo = ind is None
        if nuevo:
            ind = Indicador(workspace=ws, nombre=o["nombre"])
        mapa = {
            "fuente": o["fuente"],
            "metrica": o["metrica"],
            "sentido_bueno": o["sentido"],
            "agregacion": o["agregacion"],
            "comparacion": o["comparacion"],
            "ventana_dias": o["ventana"],
            "rezago_dias": o["rezago"],
            "umbral_amarillo": o["amarillo"],
            "umbral_rojo": o["rojo"],
            "linea_base": o["base"],
            "volumen_minimo": o["volumen_minimo"],
            "cobertura_minima": o["cobertura"],
        }
        for campo, valor in mapa.items():
            if valor is not None:
                setattr(ind, campo, valor)
        if o["configurado"]:
            ind.configurado = _si_no(o["configurado"])
        if o["visible_cliente"]:
            ind.visible_cliente = _si_no(o["visible_cliente"])
        if o["cuenta"]:
            cuenta = SocialAccount.objects.filter(id=o["cuenta"], workspace=ws).first()
            if cuenta is None:
                raise CommandError("Esa cuenta no existe en este cliente.")
            ind.cuenta = cuenta
        try:
            ind.full_clean(exclude=["workspace"], validate_unique=False)
        except ValidationError as exc:
            raise CommandError("; ".join(exc.messages)) from exc
        ind.save()
        self.stdout.write(
            f"Indicador «{ind.nombre}» {'creado' if nuevo else 'actualizado'} en {ws.name}: {ind.get_fuente_display()}, "
            f"ventana {ind.ventana_dias} días, rezago {ind.rezago}, amarillo {ind.umbral_amarillo:g}%, rojo {ind.umbral_rojo:g}%."
        )
