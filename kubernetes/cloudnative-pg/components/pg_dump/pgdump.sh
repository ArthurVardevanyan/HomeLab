#!/bin/sh

LOCATION=/mnt/db-dump/pg_dump
mkdir "${LOCATION}"

dump_db() {
  _NAME="$1"
  _URI="$2"
  _FILE="$3"
  echo "Dumping ${_NAME}"
  _START=$(date +%s)
  pg_dump -d "${_URI}" > "${LOCATION}/${_FILE}.sql" || rm -f "${LOCATION}/${_FILE}.sql"
  pg_dump -Fc -d "${_URI}" -f "${LOCATION}/${_FILE}.db" || rm -f "${LOCATION}/${_FILE}.db"
  _END=$(date +%s)
  echo "${_NAME} dump completed in $((_END - _START))s"
}

# The two commented-out dump_db entries below still carry old AVP paths —
# AVP is switched off for this App and this file is rendered by the
# pgdump-config ExternalSecret. They are kept for historical reference only;
# to re-enable a dump, add the URI to that ExternalSecret's template and
# uncomment the matching line.
# dump_db "Clair"            "<path:secret/data/homelab/postgres#clair_uri>"       "clair"
dump_db    "Finance Tracker" "{{ .finance_tracker_uri }}"    "finance-tracker"
dump_db   "Gitea"            "{{ .gitea_uri }}"              "gitea"
dump_db   "Grafana"          "{{ .grafana_uri }}"            "grafana"
# dump_db "Homeassistant"    "<path:secret/data/homelab/homeassistant/#uri>"       "homeassistant"
dump_db   "Immich"           "{{ .immich_db_url }}"          "immich"
dump_db   "Nextcloud FPM"    "{{ .nextcloud_fpm_uri }}"      "nextcloud-fpm"
dump_db   "Quay"             "{{ .quay_uri }}"               "quay"
dump_db   "Spotify"          "{{ .spotify_uri }}"            "spotify"
dump_db   "Spotify External" "{{ .spotify_external_uri }}"   "spotify-external"
dump_db   "Stackrox"         "{{ .stackrox_uri }}"           "stackrox"
dump_db   "Zitadel"          "{{ .zitadel_uri }}"            "zitadel"
dump_db  "Open WebUI"         "{{ .open_webui_uri }}"        "open-webui"
dump_db   "LiteLLM"           "{{ .litellm_uri }}"           "litellm"

find "${LOCATION}" -maxdepth 1 -type f -empty -delete

mkdir  /tmp/.mc
cp /mnt/pg_dump/config.json /tmp/.mc/config.json

# Generate rclone config from mc-style config.json
_RC_DIR=$(mktemp -d)
_RC_CONF="${_RC_DIR}/rclone.conf"

# Parse config.json for s3-compatible storage
if [ -f /tmp/.mc/config.json ]; then
  _ENDPOINT=$(jq -r '.aliases.truenas.url' /tmp/.mc/config.json)
  _ACCESS=$(jq -r '.aliases.truenas.accessKey' /tmp/.mc/config.json)
  _SECRET=$(jq -r '.aliases.truenas.secretKey' /tmp/.mc/config.json)
  {
    echo "[truenas]"
    echo "type = s3"
    echo "provider = Other"
    echo "access_key_id = ${_ACCESS}"
    echo "secret_access_key = ${_SECRET}"
    echo "endpoint = ${_ENDPOINT}"
  } > "${_RC_CONF}"
fi

_FAILED=0
for _FILE in "${LOCATION}"/*; do
  [ -f "${_FILE}" ] || continue
  [ -s "${_FILE}" ] || { echo "SKIP empty: ${_FILE}"; _FAILED=1; continue; }
  if rclone copy --config "${_RC_CONF}" "${_FILE}" truenas:db-dump/; then
    echo "Uploaded: $(basename "${_FILE}")"
  else
    echo "FAIL: $(basename "${_FILE}")"
    _FAILED=1
  fi
done

exit "${_FAILED}"
