# Publicación automática en LinkedIn (Composio): pasos de activación

Estado al entregar: **todo apagado**. Con el código instalado y sin tocar nada, el
sistema se comporta igual que antes: las piezas de LinkedIn salen en el aviso de las
8:00 para publicarlas a mano. Ningún espacio tiene el interruptor prendido.

## Qué hace

Cada 5 minutos el comando `publicar_linkedin` busca piezas de un canal LinkedIn que:

1. están en estado `approved`,
2. cuya **última aprobación** la hizo un usuario con rol **cliente** (si aprobó el
   equipo en nombre del cliente, o el equipo levantó una pausa, **no** se publica sola),
3. tienen la hora de publicación vencida (programada o, si no hay, la propuesta) y no
   pasaron más de 24 h de atraso,
4. están en un espacio con `auto_publicar_linkedin` **prendido**, con conexión de
   Composio activa y la página de LinkedIn definida,
5. usan solo lo que Composio soporta (texto de hasta 3000 caracteres y de 1 a 20
   imágenes JPG/PNG, o un GIF solo).

Las publica como la página de la empresa, guarda el id y el enlace, pasa la pieza a
`published` y manda un correo a las dueñas. Si algo falla: pasa a `failed`, guarda el
motivo y manda correo. **No hay reintentos automáticos**: un reintento podría duplicar.

Lo que no puede publicar solo (video, PDF o carrusel, archivos propios del canal, texto
largo, página sin conectar) **se queda aprobado y sale en el aviso de las 8:00 con una
nota** que explica por qué.

## 0. Antes de nada: lo que no depende del código

La app gestionada de Composio **no incluye el permiso `w_organization_social`**, así que
no puede publicar en páginas de empresa. Hace falta:

1. Una app propia en <https://developer.linkedin.com> con el producto que concede
   `w_organization_social` (Community Management API) **aprobado por LinkedIn**. La
   solicitud está en trámite.
2. En Composio: una *auth config* de LinkedIn con «Use your own developer
   authentication» (client id y secret de esa app) y esos permisos. Copia su id (`ac_...`).
3. En la app de LinkedIn, registrar como *redirect URL* exactamente la que Composio
   muestre al crear la auth config (sin barra final; la documentación de Composio
   menciona dos direcciones distintas, usa la del panel).

Quien conecte la página debe ser **administrador** de esa página en LinkedIn.

## 1. Variables de entorno (en el servidor, nunca en el repositorio)

En `/opt/brightbean/.env`:

| Variable | Para qué |
|---|---|
| `COMPOSIO_API_KEY` | Clave de la API de Composio. **Secreto.** |
| `COMPOSIO_LINKEDIN_AUTH_CONFIG_ID` | `ac_...` de la auth config propia de LinkedIn. |
| `COMPOSIO_LINKEDIN_VERSION` | Opcional. Versión fijada de las herramientas (por defecto `20261119_00`). |
| `LINKEDIN_AUTO_MAX_ATRASO_HORAS` | Opcional. Atraso máximo para publicar sola (por defecto 24). |

Para no dejar la clave en el historial de la terminal ni en ningún chat, edítala con un
editor en el servidor (`nano /opt/brightbean/.env`), o:

```bash
read -rs -p "Clave de Composio: " K; echo
python3 /opt/brightbean/deploy/cronopios-env.py set "COMPOSIO_API_KEY=$K"; unset K
```

## 2. Instalar

`cronopios-update` (o `cronopios-update --force`) hace todo: aplica la migración
`0002_linkedin_composio`, instala la dependencia `composio` y crea el temporizador
`cronopios-linkedin.timer` (cada 5 min). Comprobar:

```bash
systemctl list-timers cronopios-linkedin.timer
cd /opt/brightbean && docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.cronopios.yml exec -T app python manage.py publicar_linkedin --dry-run
```

(En adelante `$C` abrevia `docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.cronopios.yml exec -T app python manage.py`.)

## 3. Conectar la primera página

```bash
$C conectar_linkedin --espacio "Nombre del espacio"
```

Muestra el estado y crea el **enlace de autorización**. Lo abre quien administra la
página (el cliente o la agencia), autoriza en LinkedIn y elige la página. Después:

```bash
$C conectar_linkedin --espacio "Nombre del espacio" --urn-pagina 123456789
```

El número es el de la página: sale en la dirección de administración
`linkedin.com/company/NÚMERO/admin`. El comando valida el formato y confirma que la
conexión figura `ACTIVE`. **No prende el interruptor.**

## 4. Primera prueba, con UNA pieza real y el visto bueno de la dueña de la agencia

No se prende para ningún cliente sin esto. Recomendado: la primera vez, una página
propia o de prueba.

1. Crear una pieza de LinkedIn sencilla (texto + 1 imagen JPG), con hora propuesta
   ya vencida o a pocos minutos, y que **la apruebe el usuario cliente** desde el portal.
2. Ver qué haría, sin tocar nada (muestra también espacios apagados):
   ```bash
   $C publicar_linkedin --dry-run --incluir-apagados --espacio "Nombre del espacio"
   ```
   Debe decir «publicaría» con la pieza, la página y la URL de la imagen. **Revisar que
   sea la única pieza elegible**: si hay otras aprobadas y vencidas en ese espacio
   (hasta 24 h de atraso), saldrán también en cuanto se prenda. Mover su fecha antes.
3. **La dueña de la agencia da el visto bueno explícito a esa pieza.**
4. Prender solo ese espacio, publicar y apagar:
   ```bash
   $C conectar_linkedin --espacio "Nombre del espacio" --auto-publicar si
   $C publicar_linkedin --espacio "Nombre del espacio"     # o esperar ≤ 5 min al temporizador
   $C conectar_linkedin --espacio "Nombre del espacio" --auto-publicar no
   ```
5. Comprobar: correo «Publicada en LinkedIn» con el enlace, la pieza en `published`,
   y **en LinkedIn que la imagen se ve**. Si falló, el correo trae el motivo y la
   pieza queda `failed` (no se reintenta); revisar la página antes de publicar a mano.
6. Dejar el interruptor apagado hasta confirmar la prueba y repetirla con otra pieza.

Para deshacer un post de prueba: borrarlo desde LinkedIn.

## 5. Cosas que conviene saber

- **`/media/` no pide sesión.** Las imágenes se entregan a Composio como direcciones
  públicas de `/media/`, y cualquiera que tenga el enlace puede abrir el archivo. Los
  nombres no son adivinables, pero no son secretos. Si algún cliente no admite eso,
  no se le prende el interruptor.
- Composio descarga la imagen desde `APP_URL`, que debe ser pública (`https`). En
  una instalación local (localhost) el SDK la rechaza.
- **Resultado incierto**: si la llamada se corta, o Composio dice que salió pero no
  devuelve el id, la pieza pasa a `failed` marcada como incierta y el correo avisa de
  que **hay que mirar la página de LinkedIn antes de publicar a mano**.
- Una pieza que falló puede aprobarse otra vez; irá al aviso de las 8:00 (con la nota
  «ya hubo un intento automático») para publicarse a mano. No se reintenta sola nunca.
- Si el temporizador estuviera caído, una pieza vencida hace más de 1 h aparece en el
  aviso de las 8:00 con la nota «debió publicarse sola y sigue pendiente».
- Un espacio con el interruptor apagado se comporta exactamente como antes.

## 6. Apagar / revertir

- Un cliente: `$C conectar_linkedin --espacio "..." --auto-publicar no`.
- Todo: `systemctl disable --now cronopios-linkedin.timer`.

## 7. Pendiente de confirmar con la primera prueba real

Quedó verificado en solo lectura con la cuenta de Composio: los nombres y tipos de
`LINKEDIN_CREATE_LINKED_IN_POST` y la forma de la respuesta (`data.x_restli_id`). **No se
pudo probar publicando**, así que falta confirmar:

1. Que el SDK convierte bien las direcciones de imagen en el descriptor
   `{name, mimetype, s3key}` que pide el campo `images` (el código está aislado en
   `preparar_imagenes`, en `apps/client_portal/linkedin.py`, por si hay que cambiarlo).
2. Que la versión fijada de las herramientas (`COMPOSIO_LINKEDIN_VERSION`) existe.
3. La combinación de permisos de la app de LinkedIn (la documentación de Composio avisa
   de que `w_member_social` y `r_organization_admin` no pueden usarse juntos).
4. Que el id de la conexión (`ca_...`) que devuelve `conectar_linkedin` es el mismo que
   usa luego la ejecución (el comando lo vuelve a leer de Composio cuando está activa).
