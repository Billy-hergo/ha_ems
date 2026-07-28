#!/bin/bash
# Trouve et redemarre le process/conteneur HA EMS.
#
# A executer via SSH (ex: addon "Terminal & SSH" ou "Advanced SSH & Web
# Terminal" sur Home Assistant OS/Supervised), depuis PuTTY ou tout autre
# client SSH.
#
# Usage: ./restart-ems.sh
#
# Essaie dans l'ordre :
#   1. Redemarrage propre via la CLI Supervisor ("ha addons restart")
#   2. Kill + start du conteneur Docker de l'add-on
#   3. Kill du process uvicorn brut (dernier recours)

set -uo pipefail

SLUGS=("ha_ems" "local_ha_ems")

echo "==> Tentative de redemarrage via la CLI Supervisor..."
if command -v ha >/dev/null 2>&1; then
    for slug in "${SLUGS[@]}"; do
        if ha addons info "$slug" >/dev/null 2>&1; then
            echo "    Add-on trouve: $slug"
            if ha addons restart "$slug"; then
                echo "OK: '$slug' redemarre via 'ha addons restart'."
                exit 0
            fi
            echo "    'ha addons restart $slug' a echoue, on continue avec Docker."
            break
        fi
    done
else
    echo "    CLI 'ha' non disponible ici (pas dans un shell Supervisor)."
fi

echo "==> Recherche du conteneur Docker..."
if command -v docker >/dev/null 2>&1; then
    CID=""
    for slug in "${SLUGS[@]}"; do
        CID=$(docker ps -aq --filter "name=addon_${slug}" | head -n1)
        [ -n "$CID" ] && break
    done
    if [ -n "$CID" ]; then
        NAME=$(docker inspect --format '{{.Name}}' "$CID" | sed 's#^/##')
        echo "    Conteneur trouve: $NAME ($CID)"
        echo "==> Kill forcé..."
        docker kill "$CID" >/dev/null 2>&1 || true
        echo "==> Redemarrage..."
        if docker start "$CID" >/dev/null 2>&1; then
            echo "OK: conteneur '$NAME' redemarre."
            exit 0
        else
            echo "ECHEC: 'docker start' a echoue pour $NAME."
        fi
    else
        echo "    Aucun conteneur addon_ha_ems / addon_local_ha_ems trouve."
    fi
else
    echo "    Commande 'docker' non disponible ici."
fi

echo "==> Recherche directe du process uvicorn (dernier recours)..."
PID=$(pgrep -f "uvicorn app.main:app" | head -n1)
if [ -n "$PID" ]; then
    echo "    Process trouve: PID $PID. Kill -9..."
    kill -9 "$PID"
    echo "OK: process tue. Docker devrait le relancer automatiquement (restart policy)."
    echo "    Verifiez ensuite que le dashboard EMS repond a nouveau."
    exit 0
fi

echo "ECHEC: aucun add-on, conteneur ou process HA EMS trouve sur cette machine."
exit 1
