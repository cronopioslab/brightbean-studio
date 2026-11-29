#!/usr/bin/env bash
# Cronopios: bring the server up to date with the fork, if it changed.
# Installed as /usr/local/bin/cronopios-update and run every 10 minutes by a
# systemd timer (see cronopios-actualizar.sh). Safe to run by hand.
set -euo pipefail
main() {
  local DIR=/opt/brightbean
  local COMPOSE="docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.cronopios.yml"
  cd "$DIR"
  local branch; branch="$(git rev-parse --abbrev-ref HEAD)"
  git fetch -q origin "$branch"
  # Keep the installed commands current, even when nothing else changed.
  install -m 0755 deploy/cronopios-cliente.sh /usr/local/bin/cronopios-cliente 2>/dev/null || true
  if [ "$(git rev-parse HEAD)" = "$(git rev-parse "origin/$branch")" ] && [ "${1:-}" != "--force" ]; then
    exit 0
  fi
  echo "== $(date -u) actualizando a $(git rev-parse --short "origin/$branch")"
  git reset -q --hard "origin/$branch"
  install -m 0755 deploy/cronopios-cliente.sh /usr/local/bin/cronopios-cliente
  # The whole script is already read (main below), so replacing it is safe.
  install -m 0755 deploy/cronopios-update.sh /usr/local/bin/cronopios-update
  install -m 0755 deploy/cronopios-dominio.sh /usr/local/bin/cronopios-dominio
  # Morning email (08:00 Argentina) with what has to be published by hand today.
  cat > /etc/systemd/system/cronopios-aviso.service <<UNIT
[Unit]
Description=Aviso de lo que hay que publicar a mano hoy
After=docker.service

[Service]
Type=oneshot
WorkingDirectory=$DIR
ExecStart=/usr/bin/docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.cronopios.yml exec -T app python manage.py aviso_publicar
UNIT
  cat > /etc/systemd/system/cronopios-aviso.timer <<UNIT
[Unit]
Description=Aviso diario de publicación manual

[Timer]
OnCalendar=*-*-* 08:00:00 America/Argentina/Cordoba
Persistent=true

[Install]
WantedBy=timers.target
UNIT
  systemctl daemon-reload && systemctl enable --now cronopios-aviso.timer >/dev/null 2>&1 || true
  # Automatic LinkedIn publishing (Composio): every 5 minutes. It only touches
  # workspaces whose auto_publicar_linkedin switch is ON (off by default), so it
  # is harmless to run everywhere. Needs COMPOSIO_API_KEY in the server .env.
  cat > /etc/systemd/system/cronopios-linkedin.service <<UNIT
[Unit]
Description=Publicar en LinkedIn las piezas aprobadas por el cliente
After=docker.service

[Service]
Type=oneshot
WorkingDirectory=$DIR
ExecStart=/usr/bin/docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.cronopios.yml exec -T app python manage.py publicar_linkedin
UNIT
  cat > /etc/systemd/system/cronopios-linkedin.timer <<UNIT
[Unit]
Description=Publicacion automatica en LinkedIn (cada 5 minutos)

[Timer]
OnCalendar=*:0/5
Persistent=false

[Install]
WantedBy=timers.target
UNIT
  systemctl daemon-reload && systemctl enable --now cronopios-linkedin.timer >/dev/null 2>&1 || true
  # Automatic Instagram/Facebook publishing: every 5 minutes. It only touches
  # workspaces whose auto_publicar switch (per network) is ON (off by default),
  # and reuses the Meta account connected in the app, so it needs no extra secret.
  cat > /etc/systemd/system/cronopios-meta.service <<UNIT
[Unit]
Description=Publicar en Instagram y Facebook las piezas aprobadas por el cliente
After=docker.service

[Service]
Type=oneshot
WorkingDirectory=$DIR
ExecStart=/usr/bin/docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.cronopios.yml exec -T app python manage.py publicar_meta
UNIT
  cat > /etc/systemd/system/cronopios-meta.timer <<UNIT
[Unit]
Description=Publicacion automatica en Instagram y Facebook (cada 5 minutos)

[Timer]
OnCalendar=*:2/5
Persistent=false

[Install]
WantedBy=timers.target
UNIT
  systemctl daemon-reload && systemctl enable --now cronopios-meta.timer >/dev/null 2>&1 || true
  # Métricas de GA4 y Search Console (Composio): una vez al día, después del rezago de
  # Search Console (la lectura llega hasta hoy-3). Solo lee; si no hay clientes activos no hace nada.
  cat > /etc/systemd/system/cronopios-metricas.service <<UNIT
[Unit]
Description=Traer las metricas diarias de GA4 y Search Console
After=docker.service

[Service]
Type=oneshot
WorkingDirectory=$DIR
ExecStart=/usr/bin/docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.cronopios.yml exec -T app python manage.py traer_metricas
UNIT
  cat > /etc/systemd/system/cronopios-metricas.timer <<UNIT
[Unit]
Description=Metricas diarias de GA4 y Search Console

[Timer]
OnCalendar=*-*-* 06:30:00 America/Argentina/Cordoba
Persistent=true

[Install]
WantedBy=timers.target
UNIT
  systemctl daemon-reload && systemctl enable --now cronopios-metricas.timer >/dev/null 2>&1 || true
  # The website: until there is a domain it lives at sitio.<portal address>.
  if [ -z "$(python3 deploy/cronopios-env.py get SITE_DOMAIN)" ]; then
    python3 deploy/cronopios-env.py set "SITE_DOMAIN=sitio.$(python3 deploy/cronopios-env.py get APP_DOMAIN)"
  fi
  $COMPOSE up -d --build </dev/null
  # The Caddyfile is mounted as a directory; pick up its changes.
  $COMPOSE exec -T caddy caddy reload --config /etc/caddy/Caddyfile </dev/null || true
  for i in $(seq 1 60); do $COMPOSE exec -T app python manage.py check </dev/null >/dev/null 2>&1 && break; sleep 5; done
  $COMPOSE exec -T app python manage.py asegurar_canales </dev/null || true
  docker image prune -f >/dev/null 2>&1 || true
  echo "== $(date -u) listo"
}
main "$@"
