#!/usr/bin/env bash
# Требуются Docker Compose 2.24.4+, bash, curl и Python 3.
set -euo pipefail
cd "$(dirname "$0")"
tmp=$(mktemp -d)
project="lab2-check-$(python3 -c 'import secrets; print(secrets.token_hex(4))')"
image="$project-backend"
export DB_NAME=notes DB_USER=lab_user
DB_PASSWORD=$(python3 -c 'import secrets; print(secrets.token_hex(16))')
export DB_PASSWORD

# У прогона свои том, сети и свободный порт на localhost.
cat > "$tmp/check.yml" <<YAML
services:
  backend:
    image: "$image:good"
  frontend:
    ports: !override
      - target: 80
        host_ip: 127.0.0.1
YAML
compose=(docker compose --env-file /dev/null -p "$project" -f docker-compose.yml -f "$tmp/check.yml")
cleanup() {
    "${compose[@]}" down -v --rmi local >/dev/null 2>&1 || true
    docker image rm "$image:bad" "$image:good" >/dev/null 2>&1 || true
    rm -rf "$tmp"
}
trap cleanup EXIT
cp -R backend "$tmp/backend"

build() {
    local variant=$1
    echo "docker build -f Dockerfile.$variant -t $image:$variant"
    TIMEFORMAT='  real %3R s'
    time docker build --progress=plain --build-arg PIP_INDEX_URL --build-arg PIP_TRUSTED_HOST \
        -f "$tmp/backend/Dockerfile.$variant" \
        -t "$image:$variant" "$tmp/backend" >"$tmp/build.log" 2>&1 || {
        cat "$tmp/build.log" >&2
        return 1
    }
    awk '/\] RUN pip install / {step=$1; print}
         step && $1==step && ($2=="CACHED" || $2=="DONE") {print}' "$tmp/build.log"
}

echo "Первичная сборка"
docker version --format 'Docker Engine {{.Server.Version}} ({{.Server.Os}}/{{.Server.Arch}})'
docker compose version
for variant in bad good; do build "$variant"; done

echo "Размер образа и whoami"
for variant in bad good; do
    size=$(docker image inspect -f '{{.Size}}' "$image:$variant")
    user=$(docker run --rm --entrypoint whoami "$image:$variant")
    printf '%s: %s bytes, whoami=%s\n' "$variant" "$size" "$user"
    if [[ $variant == good ]]; then [[ $user == appuser ]]; else [[ $user == root ]]; fi
done

echo "Пересборка после одного и того же изменения app.py"
printf '\n# %s\n' "$project" >> "$tmp/backend/app.py"
for variant in bad good; do build "$variant"; done

echo "Состояние сервисов"
"${compose[@]}" build frontend
"${compose[@]}" up -d --wait --wait-timeout 180 --no-build >"$tmp/up.log" 2>&1 || {
    cat "$tmp/up.log" >&2
    "${compose[@]}" logs --tail 30 >&2
    exit 1
}
"${compose[@]}" ps
base="http://$("${compose[@]}" port frontend 80)"
http=(curl --noproxy '*' -fsS --max-time 10)
notes="$base/api/notes"
code=$("${http[@]}" -o "$tmp/note" -w '%{http_code}' -H 'Content-Type: application/json' \
    -d '{"text":"Проверка тома"}' "$notes")
echo "POST /api/notes: HTTP $code"
[[ $code == 201 ]]

volume() {
    docker inspect -f '{{range .Mounts}}{{if and (eq .Type "volume") (eq .Destination "/var/lib/postgresql")}}{{.Name}}{{end}}{{end}}' "$1"
}
old=$("${compose[@]}" ps -q db)
old_volume=$(volume "$old")
echo "До пересоздания: db=${old:0:12}, volume=$old_volume"
"${compose[@]}" up -d --no-deps --force-recreate --wait --wait-timeout 90 db
new=$("${compose[@]}" ps -q db)
new_volume=$(volume "$new")
echo "После пересоздания: db=${new:0:12}, volume=$new_volume"
[[ $old != "$new" && -n $old_volume && $old_volume == "$new_volume" ]]
code=$("${http[@]}" -o "$tmp/notes" -w '%{http_code}' "$notes")
echo "GET /api/notes: HTTP $code"
[[ $code == 200 ]]
python3 - "$tmp/note" "$tmp/notes" <<'PY'
import json
import sys
from pathlib import Path
note, notes = (json.loads(Path(path).read_text()) for path in sys.argv[1:])
if note not in notes or note["text"] != "Проверка тома":
    sys.exit("После пересоздания запись пропала или изменилась")
print(f'Сохранилась запись #{note["id"]}: {note["text"]}')
PY

echo "Сетевая изоляция"
for service in backend db; do
    container=$("${compose[@]}" ps -q "$service")
    ports=$(docker inspect -f '{{len .HostConfig.PortBindings}}' "$container")
    echo "$service: опубликованных портов $ports"
    [[ $ports == 0 ]]
done
db_ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$new")
front=$("${compose[@]}" ps -q frontend)
# Python берём из образа бэкенда, сетевой namespace и DNS у него от frontend.
docker run --rm -i --network "container:$front" --entrypoint python "$image:good" - "$db_ip" <<'PY'
import socket
import sys
with socket.create_connection(("backend", 5000), timeout=3):
    print("frontend -> backend:5000: TCP OK")
for host in ("db", sys.argv[1]):
    try:
        conn = socket.create_connection((host, 5432), timeout=3)
    except OSError as exc:
        print(f"frontend -> {host}:5432: {exc}")
    else:
        conn.close()
        sys.exit(f"Нарушена изоляция: frontend подключился к {host}:5432")
PY
"${compose[@]}" exec -T backend python -c \
    'import socket; socket.create_connection(("db", 5432), timeout=3).close(); print("backend -> db:5432: TCP OK")'
echo "PASS"
