# Métricas de GA4 y Search Console: pasos de activación

Estado al entregar: **todo apagado**. Ningún cliente tiene la lectura activa: `traer_metricas`
no lee de nadie hasta que se configure y se active un cliente. Las pestañas nuevas del
portal («Métricas» y «Reportes») solo aparecen cuando el cliente tiene algo que mostrar.

## Qué hace

Cada día, `traer_metricas` lee **solo lectura** (nunca escribe en Google) las métricas de GA4 y de
Search Console de cada cliente activo, por Composio, y las guarda por día. Lo que guarda alimenta:

1. los **indicadores del semáforo** que lo pidan (los mismos valores diarios que carga
   `cargar_indicador`; el cálculo del semáforo no cambia), y
2. la pestaña **Métricas**: la del cliente (solo agregados, tendencias en lenguaje neutro) y la
   vista interna (con todos los clientes: estado de la lectura y cifras principales; por cliente:
   además páginas con más clics, notas y errores).

Herramientas (versión fijada `20261116_00`, la de la documentación de Composio, en las dos):
`GOOGLE_ANALYTICS_RUN_REPORT` y `GOOGLE_SEARCH_CONSOLE_SEARCH_ANALYTICS_QUERY`.

## Qué se guarda por día

| Fuente | Métrica (`metrica`) | Detalle |
|---|---|---|
| GA4 | `sessions`, `users`, `engaged_sessions` | `totalUsers` para usuarios |
| GA4 | `engagement_rate` | sesiones con interacción / sesiones, recalculada |
| GA4 | `channel_sessions@<canal>` | sesiones por grupo de canales predeterminado |
| GA4 | `key_events` | total de eventos clave del día (métrica `keyEvents` de GA4) |
| GA4 | `key_event@<evento>` | uno por cada evento configurado (`eventCount` de ese evento) |
| Search Console | `clicks`, `impressions` | |
| Search Console | `ctr` | **clics / impresiones**, recalculado (nunca el promedio de CTR) |
| Search Console | `position` | posición; al agregar se **pondera por impresiones** |
| Search Console | `page_clicks@<URL>` (y `page_impressions`, `page_ctr`, `page_position`) | las N páginas con más clics de cada día (por defecto 50) |

Para que un indicador del semáforo use una de estas métricas: `--fuente ga4` o `--fuente search_console`
y `--metrica` con el nombre de la tabla (ej. `sessions`, `key_event@generate_lead`, `clicks`,
`page_clicks@https://ejemplo.com/blog/`).

## Reglas de los datos

- **`data.rows` ausente = sin datos, no 0.** Una respuesta sin filas no escribe ceros.
- **0 es un cero medido; «sin dato» es NULL.** Un evento clave que **no existe en GA4** se guarda
  como NULL todos los días. Un evento que sí existe (aparece en los últimos 90 días) y no se
  disparó un día con tráfico es 0 real. Un día en que GA4 no devolvió nada queda sin dato.
- **Nunca se pisa un valor real con NULL.** Una respuesta vacía por una falla rara no borra historia.
- **Releer un día reemplaza su valor, no lo duplica** (único por cliente, fuente, métrica, dimensión y día).
- **Rezago.** GA4 se lee hasta ayer; Search Console hasta hoy−3 (y respeta el
  `firstIncompleteDate` que informa la API). Cada corrida vuelve a leer los últimos 7 días, porque los datos se completan después.
- Los NULL **no** pasan al semáforo: solo valores reales, y un día sin dato cuenta como día sin datos.

## Si la API falla

No se escribe nada. El semáforo no se pone rojo por eso: un indicador sin datos queda **gris**, y uno
con historia sigue con lo que tenía. Se guarda el motivo (se ve en la vista interna) y llega **un
correo por problema nuevo** (no uno por día). Con la **cuota** agotada se corta toda la corrida y se
sigue al día siguiente. Cada corrida tiene un tope de llamadas (`METRICAS_MAX_LLAMADAS`, 150) y una pausa
entre llamadas (`METRICAS_PAUSA_SEGUNDOS`, 1 s); el relleno sigue donde quedó.

## Las conversiones (`keyEvents`) van en su propia consulta

`keyEvents` se pide **solo**, en una consulta aparte y la última de cada tramo; sesiones, usuarios,
interacción, canales y el conteo por evento van en otras. Si la consulta de `keyEvents` falla (una
propiedad que la rechace, un error de Google):

- **Todo lo demás se guarda igual.** La lectura no se marca como error.
- Las conversiones totales de esos días quedan **«sin dato» (NULL): nunca 0**. En el semáforo, un
  indicador sobre `key_events` queda **gris**, nunca rojo; si ya tenía valores reales, los conserva.
- Queda un **aviso** (no un error): se ve en la vista interna de Métricas y en la lista de clientes
  («Con aviso»), se muestra al correr `traer_metricas` y llega **un correo por aviso nuevo**. Se borra solo
  cuando las conversiones vuelven a leerse. El cliente solo ve «Sin datos todavía», sin el motivo.
- Si el fallo es de **cuota**, se guarda lo ya leído de ese tramo y se corta la corrida (como cualquier cuota).
  Si es el **tope de llamadas**, se guarda lo leído y se sigue mañana.
- Las conversiones de días anteriores se completan en la corrida siguiente (se vuelven a leer los últimos días).
  Para rehacerlas más atrás: `$C traer_metricas --espacio "Cliente" --dias 90`.

## 0. Antes de nada

En Composio (panel), crear una configuración de autenticación de **Google Analytics** y otra de
**Google Search Console**. Composio ofrece OAuth gestionado para las dos, con permisos de solo lectura
(`analytics.readonly` y `webmasters.readonly`). Copiar sus ids (`ac_...`).
Quien autorice debe tener acceso a la propiedad de GA4 (mínimo lector) y al sitio en Search Console.

## 1. Variables de entorno (en el servidor, nunca en el repositorio)

En `/opt/brightbean/.env`: `COMPOSIO_API_KEY` (la misma de LinkedIn), `COMPOSIO_GA4_AUTH_CONFIG_ID`,
`COMPOSIO_GSC_AUTH_CONFIG_ID`. Opcionales: `COMPOSIO_GA4_VERSION`, `COMPOSIO_GSC_VERSION`,
`METRICAS_MAX_LLAMADAS`, `METRICAS_PAUSA_SEGUNDOS`. No pegues la clave en el chat.

## 2. Instalar

`cronopios-update --force` aplica la migración `0002_metricas_composio` y crea el temporizador
`cronopios-metricas.timer` (todos los días 06:30, hora de Córdoba, después del rezago de Search Console).
En adelante `$C` abrevia `docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.cronopios.yml exec -T app python manage.py`.

## 3. Configurar el primer cliente

```bash
$C configurar_metricas --espacio "Cliente" --ga4-propiedad 123456789 --gsc-sitio sc-domain:ejemplo.com \
     --eventos "generate_lead,purchase"
$C configurar_metricas --espacio "Cliente" --enlace ga4     # enlace para que autorice GA4
$C configurar_metricas --espacio "Cliente" --enlace gsc     # ídem Search Console
$C configurar_metricas --espacio "Cliente" --verificar      # debe decir ACTIVE en las dos
$C configurar_metricas --espacio "Cliente" --activo si      # recién ahora se lee
```

El sitio de Search Console va **exactamente como lo lista Google**: `sc-domain:ejemplo.com` o la
URL con barra final. Si ya tienes los ids `ca_...` de las cuentas conectadas en Composio:
`--cuenta-ga4 ca_...` y `--cuenta-gsc ca_...`.

## 4. Primera prueba y relleno inicial

1. Ver el plan sin llamar a Composio: `$C traer_metricas --espacio "Cliente" --relleno --dry-run`.
2. **Con el visto bueno de la dueña de la agencia**: `$C traer_metricas --espacio "Cliente" --relleno`
   (90 días hacia atrás, en tramos de 30 días, del más reciente al más antiguo). Si se corta por el tope
   de llamadas o la cuota, vuelve a correrlo: sigue donde quedó.
3. Comparar 2 o 3 días contra la pantalla de GA4 y de Search Console antes de fiarse de los números.
4. Crear los indicadores (`configurar_indicador`) y mirar `$C ver_semaforo --espacio "Cliente"`.

## 5. Cosas que conviene saber

- Las fechas de GA4 son las de la zona horaria **de la propiedad**; las de Search Console, las del Pacífico de EE. UU.
  Se guardan tal cual, sin convertir.
- Search Console conserva unos 16 meses; GA4 puede aplicar umbrales de privacidad o muestreo.
- Las páginas con más clics y las notas internas **no** se muestran al cliente.
- Datos de los clientes: solo en la base de datos, nunca en el repositorio.

## 6. Apagar

Un cliente: `$C configurar_metricas --espacio "Cliente" --activo no`. Todo: `systemctl disable --now cronopios-metricas.timer`.

## 7. Pendiente de confirmar con la primera lectura real

No se ejecutó ningún informe real (solo se verificaron los esquemas de las herramientas). Falta confirmar:

1. Que el OAuth gestionado de Composio para GA4 y Search Console funciona con estas cuentas.
2. Que la versión fijada `20261116_00` se acepta para las dos herramientas.
3. Eventos clave: se guarda el total con la métrica `keyEvents` (confirmada por la agencia con una propiedad real) y, además, `eventCount` por cada evento configurado.
4. El tamaño de página de Search Console: el esquema dice hasta 25 000 filas, pero su propio texto dice 5 000; se usa 5 000 y se pagina.

## Formato del CSV de `cargar_indicador` (para cargar historia mientras tanto)

```
fecha,valor
2026-11-01,134
2026-11-02,127.5
```

UTF-8, separador **coma**, exactamente **dos columnas**, fecha `AAAA-MM-DD`, valor numérico con **punto**
decimal y sin separador de miles. La primera línea puede ser un encabezado; las líneas en blanco se
ignoran. Cualquier otra línea (tres columnas, coma decimal, valor vacío, `nan`) detiene la carga con
el número de línea y **no carga nada**. Volver a cargar una fecha la reemplaza.
