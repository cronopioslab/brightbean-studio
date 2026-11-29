# Semáforo de atención: cómo se usa

Dónde se ve:

- **Interno:** barra lateral → **Semáforo** (`/workspace/<cliente>/semaforo/`) y, con todos los
  clientes juntos, `/semaforo/`. Lo más urgente primero: rojo, amarillo, gris, verde. Cada
  indicador muestra valor actual, cambio, color y la razón en una línea. Solo el equipo
  (un usuario con rol *cliente* no entra).
- **Cliente:** su pestaña **Reportes** del portal. Por defecto ve tendencias en lenguaje
  positivo y neutro, sin colores ni razones. Con el interruptor prendido ve el semáforo completo.

No hay datos de ningún cliente en el repositorio: todo se configura en la base de datos.
Hasta que se configure un indicador, nada cambia (el portal sigue mostrando «Pronto vas a ver tus reportes»).

## Colores

| Color | Cuándo |
|---|---|
| **Gris** | No hay datos que evaluar: sin configurar, sin datos, datos incompletos, 0 en los dos períodos, período anterior en 0, volumen muy chico o falta la línea base. **Nunca se pinta verde ni rojo en estos casos.** Un evento clave en 0 por falta de configuración es gris. |
| **Rojo** | Empeoró al menos el umbral rojo (por defecto 25 %). |
| **Amarillo** | Empeoró al menos el umbral amarillo (por defecto 10 %), **o** hay un experimento activo sobre el indicador. |
| **Verde** | Dentro de lo esperado o mejor. |

«Empeoró» depende del sentido bueno del indicador (que suba o que baje).

## Reglas del cálculo

- **Períodos de igual largo.** Se compara la ventana actual (`ventana_dias`, 28 por defecto) con
  la inmediatamente anterior, del mismo largo. Opcionalmente también contra la **línea base**
  (valor de una ventana completa): `--comparacion anterior|base|ambos` (con «ambos» manda el peor).
- **Rezago.** La ventana actual termina `rezago` días antes de hoy. Search Console: **3 días** por
  defecto (otras fuentes: 1; hoy nunca cuenta). Los últimos días, todavía incompletos, no pintan un
  rojo falso. Se puede cambiar por indicador con `--rezago`.
- **Cobertura.** Cada período necesita al menos el 70 % de los días con datos (`--cobertura`); si
  no, queda gris «Datos incompletos». Con cobertura parcial suficiente, las sumas se normalizan a
  una ventana completa para que un día que falta no parezca una caída.
- **Volúmenes chicos.** `--volumen-minimo N`: si el período anterior suma menos que N, gris
  «Volumen muy chico» (un salto de 5 a 2 clics no es una alarma).
- **Experimento activo.** Mientras haya un experimento activo sobre el indicador, es amarillo,
  **salvo** que la caída pase el umbral rojo —contra el período anterior o contra el punto de
  partida del experimento—: gana el rojo, con la nota **«caída durante experimento»**. Si el
  indicador está gris, sigue gris (con una nota). Experimentos con fecha prevista vencida avisan
  que conviene cerrarlos.
- **Al cerrar** un experimento se guarda el resultado contra su línea base (mejoró, empeoró o sin
  cambio claro, según el umbral amarillo del indicador) y se muestra en la vista interna y, en
  lenguaje neutro, al cliente (45 días). Si el experimento duró menos que la ventana, el aviso lo dice.

## Configurar (por comando; también en el admin)

En adelante `$C` abrevia `docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.cronopios.yml exec -T app python manage.py`.

```bash
# Indicador (crea o actualiza; solo cambia lo que se indica)
$C configurar_indicador --espacio "Cliente" --nombre "Clics orgánicos" --fuente search_console \
     --metrica clicks --sentido sube --amarillo 10 --rojo 25 --base 4200 --volumen-minimo 50
# Un evento clave que todavía no se mide: gris hasta que se configure
$C configurar_indicador --espacio "Cliente" --nombre "Formularios enviados" --fuente ga4 --configurado no
# Valores diarios (Search Console, GA4 o a mano)
$C cargar_indicador --espacio "Cliente" --nombre "Clics orgánicos" --archivo clics.csv   # fecha,valor
$C cargar_indicador --espacio "Cliente" --nombre "Clics orgánicos" --fecha 2026-11-20 --valor 134
# Experimentos
$C experimento_semaforo --espacio "Cliente" --indicador "Clics orgánicos" --titulo "Títulos nuevos" --inicio 2026-11-01 --fin 2026-12-15
$C experimento_semaforo --espacio "Cliente" --listar
$C experimento_semaforo --espacio "Cliente" --cerrar ID
# Ver el semáforo en la terminal / decidir si el cliente ve el semáforo completo
$C ver_semaforo --espacio "Cliente"
$C semaforo_cliente --espacio "Cliente" --mostrar si    # apagado por defecto
```

## De dónde salen los datos

BrightBean **no trae** integración con Search Console ni con GA4. Hoy hay dos fuentes:

1. **Métricas de redes ya conectadas** (`--fuente red --cuenta ID --metrica reach`): se leen de las
   estadísticas diarias que BrightBean ya guarda.
2. **Valores cargados** (`cargar_indicador`, admin o un script diario que exporte un CSV): sirve
   para Search Console, GA4 o cualquier otra cosa. El semáforo es igual para todas las fuentes;
   `search_console` y `ga4` solo ponen el rezago habitual.

Conectar Search Console o GA4 directamente queda para una segunda etapa: solo habría que llenar
`PuntoIndicador` desde un conector; el cálculo no cambia.

## Para tener en cuenta

- El título de un experimento **sí se muestra al cliente** («Estamos probando un cambio: …»); la
  descripción es interna. Redacta los títulos pensando en que el cliente los lee.
- Que un indicador sea `--visible-cliente no` lo oculta de la vista del cliente.
- Un indicador nuevo sin valores es gris «Sin datos todavía»: no hay falsas alarmas al empezar.
