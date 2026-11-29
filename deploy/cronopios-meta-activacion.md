# Publicación automática en Instagram y Facebook: pasos de activación

Estado al entregar: **todo apagado**. Con el código instalado y sin tocar nada, el
sistema se comporta igual que antes: las piezas de Instagram y Facebook salen en el
aviso de las 8:00 para publicarlas a mano. Ningún cliente tiene el interruptor prendido.

## Qué hace

No publica con código nuevo: reutiliza los publicadores de Facebook e Instagram que ya
trae BrightBean (contenedores, carruseles, varias fotos, espera del procesamiento). Lo
nuevo es la compuerta de seguridad, igual que en LinkedIn. Cada 5 minutos el comando
`publicar_meta` busca piezas de un canal de validación de Instagram o Facebook que:

1. están en `approved`,
2. cuya **última aprobación** la hizo un usuario con rol **cliente** (si aprobó el
   equipo en nombre del cliente, o el equipo levantó una pausa, **no** se publica sola),
3. tienen la hora de publicación vencida (programada o, si no hay, la propuesta) y no
   pasaron más de 24 h de atraso,
4. están en un cliente con el interruptor **de esa red** prendido, con una cuenta real
   conectada y activa,
5. cumplen los límites de Meta (abajo).

Publica con la **cuenta real** (la que tiene el token), no con el canal de validación,
guarda el id, pasa la pieza a `published` y manda un correo a las dueñas. Si algo falla:
pasa a `failed`, guarda el motivo y manda correo. **No hay reintentos automáticos**:
Meta no documenta ninguna protección contra duplicados, así que un reintento podría
publicar dos veces.

Lo que no puede publicar solo se queda aprobado y sale en el aviso de las 8:00 **con una
nota** que explica por qué.

## Alcance de esta primera versión

| Red | Se publica sola | Va a mano (con nota) |
|---|---|---|
| Instagram | Una imagen JPEG, o un carrusel de 2 a 10 imágenes JPEG | Reels, historias, videos, PNG/GIF/otros formatos, texto sin imagen |
| Facebook | Solo texto, o 1 a 10 fotos JPG/PNG | Videos, Reels, historias, GIF |

Comprobaciones antes de publicar: Instagram, JPEG de hasta 8 MB con proporción entre 4:5
y 1,91:1, texto de hasta 2200 caracteres, 30 hashtags y 20 menciones. Facebook, fotos de
hasta 4 MB. Si no se puede comprobar la proporción de una imagen de Instagram, va a mano.
Tope blando de 25 publicaciones automáticas por cliente, red y 24 h (Instagram permite
50); las que sobren esperan, no fallan.

Reels, historias y videos quedan para una segunda versión: necesitan validar el video y
esperas largas, y los Reels de Facebook usan una subida en varios pasos.

## 0. Antes de nada: lo que no depende del código

La app de Meta es la que ya usa BrightBean para conectar cuentas
(`PLATFORM_FACEBOOK_APP_ID`/`SECRET` y `PLATFORM_INSTAGRAM_APP_ID`/`SECRET`).

- **Permisos.** Facebook: `pages_manage_posts`, `pages_read_engagement`, `pages_show_list`.
  Instagram: `instagram_basic` e `instagram_content_publish` (con login de Facebook), o
  `instagram_business_basic` e `instagram_business_content_publish` (con login de
  Instagram). La cuenta de Instagram debe ser **Business o Creator**, y con login de
  Facebook debe estar vinculada a una página.
- **Standard vs Advanced Access.** Con acceso *Standard* solo se publica en cuentas y
  páginas de personas que **tienen un rol en tu app de Meta**. Para publicar en cuentas
  de clientes sin rol hace falta *Advanced Access*, que exige **App Review** y
  **Business Verification**. Para el primer cliente puede bastar con darle un rol
  (tester o administrador) en la app, pero la documentación de Meta no lo afirma con
  esas palabras: hay que confirmarlo en la primera prueba.
- Quien conecte la cuenta debe poder gestionar la página (tarea CREATE_CONTENT o MANAGE).

## 1. Instalar

`cronopios-update` (o `cronopios-update --force`) aplica la migración
`0003_meta_instagram_facebook` y crea el temporizador `cronopios-meta.timer` (cada 5 min,
desfasado 2 minutos del de LinkedIn). No hay variables de entorno obligatorias nuevas;
opcionales: `META_AUTO_MAX_ATRASO_HORAS` (24) y `META_AUTO_MAX_POR_DIA` (25).
Comprobar:

```bash
systemctl list-timers cronopios-meta.timer
```

En adelante `$C` abrevia `docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.cronopios.yml exec -T app python manage.py`.

## 2. Conectar la primera cuenta

1. En el panel, dentro del espacio del cliente: **Ajustes > conectar cuenta** (Instagram
   o Facebook), con el inicio de sesión normal de Meta. Es la cuenta real con el token.
2. Enlazarla con la publicación automática:
   ```bash
   $C conectar_meta --espacio "Nombre del espacio" --red instagram
   $C conectar_meta --espacio "Nombre del espacio" --red facebook --crear-canal
   ```
   Si hay más de una cuenta posible, el comando las lista y se elige con `--cuenta ID`.
   Facebook no tiene canal de validación por defecto (a propósito, para no crearlo en
   todos los clientes): `--crear-canal` lo crea solo para este cliente.
3. El comando muestra el estado de la conexión y cuándo vence el token. **No prende el
   interruptor.**

El canal de validación sigue siendo donde el cliente aprueba; la cuenta real solo se usa
para publicar. No programes piezas directamente en la cuenta real mientras uses esto.

## 3. Primera prueba, con UNA pieza real y el visto bueno de la dueña de la agencia

No se prende para ningún cliente sin esto. Recomendado: la primera vez, una cuenta propia
o de prueba.

1. Crear una pieza sencilla (texto + 1 imagen JPEG cuadrada), con hora propuesta vencida
   o a pocos minutos, y que **la apruebe el usuario cliente** desde el portal.
2. Ver qué haría, sin tocar nada (incluye clientes apagados):
   ```bash
   $C publicar_meta --dry-run --incluir-apagados --espacio "Nombre del espacio" --red instagram
   ```
   Debe decir «publicaría» con la cuenta, el texto y la URL de la imagen. **Revisar que
   sea la única pieza elegible** de esa red en ese cliente: las demás aprobadas y vencidas
   (hasta 24 h de atraso) saldrían también al prender. Mover su fecha antes.
3. **La dueña de la agencia da el visto bueno explícito a esa pieza.**
4. Prender, publicar y apagar:
   ```bash
   $C conectar_meta --espacio "Nombre del espacio" --red instagram --auto-publicar si
   $C publicar_meta --espacio "Nombre del espacio" --red instagram     # o esperar ≤ 5 min
   $C conectar_meta --espacio "Nombre del espacio" --red instagram --auto-publicar no
   ```
5. Comprobar: correo «Publicada en Instagram», pieza en `published`, y **en la red que
   se ve bien** (imagen, texto, proporción). Si falló, el correo trae el motivo y la pieza
   queda `failed` (no se reintenta).
6. Dejar el interruptor apagado hasta confirmar la prueba.

Para deshacer una publicación de prueba: borrarla desde Instagram o Facebook.

## 4. Cosas que conviene saber

- **`/media/` no pide sesión.** Meta descarga las imágenes de una dirección pública de
  `/media/`; cualquiera con el enlace puede abrir el archivo. Los nombres no son
  adivinables, pero no son secretos. Si algún cliente no admite eso, no se le prende.
- `APP_URL` debe ser pública (`https`): Meta no puede descargar desde localhost.
- **Resultado incierto**: si la llamada se corta, hay un error 5xx o Meta tarda de más en
  procesar, la pieza pasa a `failed` marcada como incierta y el correo avisa de que **hay
  que mirar la red antes de publicar a mano**. Solo un rechazo claro de Meta (error 4xx o
  límite) se trata como fallo seguro.
- **Token vencido**: si la conexión de la cuenta real se cae, esa red va a mano con la
  nota «hay que reconectarla». Reconectar en el panel y correr `conectar_meta` otra vez.
- El enlace que devuelve BrightBean para Instagram se arma con el id del medio y puede no
  abrir; la publicación queda registrada igual (id en la pieza).
- Una pieza que falló puede aprobarse otra vez; irá al aviso de las 8:00 con la nota «ya
  hubo un intento automático». No se reintenta sola nunca.
- Si el temporizador estuviera caído, una pieza vencida hace más de 1 h aparece en el
  aviso de las 8:00 con la nota «debió publicarse sola y sigue pendiente».

## 5. Apagar / revertir

- Un cliente y una red: `$C conectar_meta --espacio "..." --red instagram --auto-publicar no`.
- Todo: `systemctl disable --now cronopios-meta.timer`.

## 6. Pendiente de confirmar con la primera prueba real

No se pudo publicar de verdad desde aquí, así que falta confirmar:

1. Que Meta acepta publicar en la cuenta del primer cliente con acceso *Standard* (rol en
   la app) o si ya hace falta *Advanced Access*.
2. Que la cuota de 50 publicaciones al día es la vigente (la documentación de Meta dice
   50 en unos sitios y 100 en otro).
3. Que la política de «solo JPEG» en Instagram sigue vigente: la documentación lo dice,
   pero se aplica de forma estricta aquí (un PNG va a mano) por ser lo más seguro.
