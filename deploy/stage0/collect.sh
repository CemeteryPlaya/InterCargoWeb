#!/usr/bin/env bash
# Этап 0 CI/CD: снимок прода (только чтение). Запускается владельцем от root на VPS:
#   bash /root/collect.sh [PROJECT_DIR]
# PROJECT_DIR по умолчанию = WorkingDirectory= из `systemctl cat cargointer`.
# Результат: $STAGE0_OUT_DIR (по умолчанию $HOME) / stage0-<YYYYMMDD>.tar.gz
#
# Принципы:
#  * ничего не меняет в проекте и в системе (git запускается с GIT_OPTIONAL_LOCKS=0
#    от владельца репозитория, чтобы не перезаписать индекс от имени root);
#  * значения секретов не читаются и не печатаются: из файла окружения проекта берутся
#    только ИМЕНА переменных и признак пустоты DB_HOST; Environment= в юнитах и
#    значения вида KEY=/TOKEN=/PASSWORD= в cron скрываются;
#  * любая отсутствующая команда/юнит/путь пишется в раздел и не прерывает сбор —
#    поэтому здесь НЕТ `set -e` (осознанно; `-u` и `pipefail` включены).
set -u -o pipefail

export LC_ALL=C
export PATH="$PATH:/usr/local/sbin:/usr/sbin:/sbin"
umask 077

if [[ ${1:-} == -h || ${1:-} == --help ]]; then
    sed -n '2,6p' "$0"
    exit 0
fi

if [[ $(id -u) -ne 0 ]]; then
    echo "ВНИМАНИЕ: скрипт запущен не от root — часть разделов будет пустой (ошибки видны в info.txt)." >&2
fi

WORK=$(mktemp -d) || { echo "не удалось создать временный каталог" >&2; exit 1; }
trap 'rm -rf "$WORK"' EXIT
INFO="$WORK/info.txt"
CUR="$INFO"
: >"$INFO"

# ---------------------------------------------------------------- вспомогательное

# tmo SECONDS CMD... — с таймаутом, если есть `timeout`.
tmo() {
    local secs=$1
    shift
    if command -v timeout >/dev/null 2>&1; then
        timeout "$secs" "$@"
    else
        "$@"
    fi
}

# run_section NAME CMD... — заголовок + вывод команды в $CUR; сбой команды пишется в раздел.
run_section() {
    local name=$1 rc=0
    shift
    printf '=== %s ===\n' "$name" >>"$CUR"
    if ! command -v "$1" >/dev/null 2>&1; then
        printf '(command not found: %s)\n\n' "$1" >>"$CUR"
        return 0
    fi
    "$@" >>"$CUR" 2>&1 || rc=$?
    if [[ $rc -ne 0 ]]; then
        printf '(exit code %s)\n' "$rc" >>"$CUR"
    fi
    printf '\n' >>"$CUR"
    return 0
}

# run_raw_section NAME FILE CMD... — stdout команды целиком в FILE (без заголовков),
# в info.txt — только заголовок, число строк, код выхода и начало stderr.
run_raw_section() {
    local name=$1 file=$2 rc=0 errf="$WORK/.stderr"
    shift 2
    printf '=== %s ===\n' "$name" >>"$INFO"
    : >"$file"
    if ! command -v "$1" >/dev/null 2>&1; then
        printf '(command not found: %s)\n\n' "$1" >>"$INFO"
        return 0
    fi
    "$@" >"$file" 2>"$errf" || rc=$?
    printf '(output: %s, %s lines, exit code %s)\n' \
        "$(basename "$file")" "$(wc -l <"$file")" "$rc" >>"$INFO"
    if [[ -s $errf ]]; then
        printf 'stderr:\n' >>"$INFO"
        head -n 20 "$errf" >>"$INFO"
    fi
    printf '\n' >>"$INFO"
    return 0
}

# run_as USER DIR CMD... — внешняя команда от имени USER в каталоге DIR.
run_as() {
    local user=$1 dir=$2
    shift 2
    local envs=(env GIT_OPTIONAL_LOCKS=0 PYTHONDONTWRITEBYTECODE=1)
    if [[ -z $user || $user == "$(id -un)" ]]; then
        (cd "$dir" && "${envs[@]}" "$@")
    elif command -v runuser >/dev/null 2>&1; then
        (cd "$dir" && runuser -u "$user" -- "${envs[@]}" "$@")
    elif command -v sudo >/dev/null 2>&1; then
        (cd "$dir" && sudo -n -u "$user" "${envs[@]}" "$@")
    else
        echo "(cannot switch to user $user: no runuser/sudo)" >&2
        return 127
    fi
}

# git в проекте: от владельца репозитория, без записи в индекс.
G() {
    run_as "$GIT_USER" "$PROJECT" git -c "safe.directory=$PROJECT" "$@"
}

# --- redaction begin -------------------------------------------------------
# Скрываем ТОЛЬКО значения; имена переменных остаются видимыми.

# Environment=/SetCredential=: значения -> <redacted>, склеивает строки с "\" на конце,
# понимает "Environment = ..." и кавычки "A=1" 'B=2 3'.
redact_env() {
    awk '
        function nm(t,   k) {
            k = index(t, "=")
            if (k > 0) return substr(t, 1, k - 1) "=<redacted>"
            return "<redacted>"
        }
        function emit_env(s,   i, n, c, q, qc, tok, out) {
            out = "Environment="; tok = ""; q = 0; qc = ""
            n = length(s)
            for (i = 1; i <= n; i++) {
                c = substr(s, i, 1)
                if (!q && (c == "\"" || c == "\047")) { q = 1; qc = c; continue }
                if (q && c == qc) { q = 0; continue }
                if (!q && (c == " " || c == "\t")) {
                    if (tok != "") out = out (out == "Environment=" ? "" : " ") nm(tok)
                    tok = ""; continue
                }
                tok = tok c
            }
            if (tok != "") out = out (out == "Environment=" ? "" : " ") nm(tok)
            print out
        }
        /^[[:space:]]*(Environment|SetCredential|SetCredentialEncrypted)[[:space:]]*=/ {
            line = $0
            while (line ~ /\\[[:space:]]*$/) {
                sub(/\\[[:space:]]*$/, "", line)
                if ((getline nxt) > 0) line = line " " nxt; else break
            }
            key = line; sub(/[[:space:]]*=.*/, "", key); sub(/^[[:space:]]*/, "", key)
            val = line; sub(/^[^=]*=[[:space:]]*/, "", val)
            if (key == "Environment") { emit_env(val) }
            else {
                k = index(val, ":")
                if (k > 0) print key "=" substr(val, 1, k - 1) ":<redacted>"
                else print key "=<redacted>"
            }
            next
        }
        { print }
    '
}

# Учётные данные в URL (user:pass@host, token@host) и токены Telegram-бота.
scrub_urls() {
    sed -E 's#(://[^/@[:space:]]+):[^/@[:space:]]*@#\1:***@#g; s#(://)[^/@:[:space:]]+@#\1***@#g; s/bot[0-9]+:[A-Za-z0-9_-]+/bot***/g'
}

# Значения вида KEY=/TOKEN=/PASSWORD=/SECRET=/PASS= (не для pip freeze: там "keycloak==1").
scrub_kv() {
    sed -E 's/((KEY|SECRET|TOKEN|PASSWORD|PASS)[A-Za-z0-9_]*=)[^[:space:]]+/\1***/Ig'
}

redact_text() { scrub_urls | scrub_kv; }
redact_all() { redact_env | scrub_urls | scrub_kv; }
# --- redaction end ---------------------------------------------------------

# Имя-только: значение свойства юнита (User, WorkingDirectory и т.п.).
unit_prop() {
    systemctl show -p "$2" "$1" 2>/dev/null | sed -n "s/^$2=//p" | head -n 1
}

# ---------------------------------------------------------------- определение проекта

PROJECT=${1:-}
if [[ -z $PROJECT ]]; then
    PROJECT=$(systemctl cat cargointer 2>/dev/null |
        sed -n 's/^[[:space:]]*WorkingDirectory=//p' | head -n 1 | sed 's/^[-!+]*//')
fi
if [[ -z $PROJECT ]]; then
    PROJECT=$(unit_prop cargointer WorkingDirectory)
fi
if [[ -z $PROJECT || ! -d $PROJECT ]]; then
    echo "Не удалось определить каталог проекта. Запустите: bash $0 /путь/к/проекту" >&2
    exit 2
fi
PROJECT=${PROJECT%/}
export PROJECT

APP_USER=$(unit_prop cargointer User)
[[ -n $APP_USER ]] || APP_USER=root
export APP_USER
APP_UID=$(id -u "$APP_USER" 2>/dev/null || echo "")

GIT_USER=$(stat -c %U "$PROJECT/.git" 2>/dev/null || echo "")
[[ -n $GIT_USER ]] || GIT_USER=root

# Все юниты, ссылающиеся на проект (+ три известных), без дублей.
mapfile -t UNITS < <(
    {
        printf '%s\n' cargointer cargointer-qcluster
        systemctl list-unit-files --no-legend --no-pager 'cargointer*.service' 2>/dev/null |
            awk '{print $1}' | sed 's/\.service$//'
        grep -rlF -- "$PROJECT" /etc/systemd/system /lib/systemd/system /usr/lib/systemd/system 2>/dev/null |
            grep '\.service$' | sed 's#.*/##; s/\.service$//'
    } | sort -u
)

# Python окружения проекта: из ExecStart юнитов, затем типовые каталоги.
find_python() {
    local c
    for c in $(systemctl cat "${UNITS[@]}" 2>/dev/null |
        grep -oE '/[^ ]+/bin/(python[0-9.]*|gunicorn)' | sed -E 's#/bin/[^/]+$##' | sort -u) \
        "$PROJECT/.venv" "$PROJECT/venv" "$PROJECT/env"; do
        if [[ -x $c/bin/python ]]; then
            echo "$c/bin/python"
            return 0
        fi
    done
    command -v python3 2>/dev/null || true
}
PY=$(find_python)
export PY

# ---------------------------------------------------------------- info.txt

# shellcheck disable=SC2016  # $(…) и $* раскрывает внутренний bash -c, а не этот скрипт
run_section meta bash -c '
    echo "date: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "host: $(hostname)"
    echo "runner: $(id -un) (uid $(id -u))"
    echo "script_args: $*"
' _ "$@"
run_section os bash -c 'grep -E "^(PRETTY_NAME|VERSION_ID)=" /etc/os-release; uname -srm'
run_section project-dir printf 'project_dir=%s\napp_user=%s (uid %s)\ngit_user=%s\nunits=%s\npython=%s\n' \
    "$PROJECT" "$APP_USER" "${APP_UID:-?}" "$GIT_USER" "${UNITS[*]}" "${PY:-?}"

run_section python-version "${PY:-python3}" -V
run_section postgres-psql-version psql -V
run_section postgres-server-version run_as postgres /tmp psql -tAc 'SHOW server_version'
run_section postgres-clusters pg_lsclusters

# shellcheck disable=SC2016  # $PROJECT раскрывает внутренний bash -c (PROJECT экспортирована)
run_section stat-paths bash -c '
    stat -c "%U:%G %a %n" "$PROJECT" /var/www/cargointer /var/www/cargointer/* "$PROJECT/.env"
'

for u in "${UNITS[@]}"; do
    run_section "systemd-show:$u" systemctl show -p KillMode,TimeoutStopSec,User,WorkingDirectory "$u"
done

gunicorn_info() {
    local p
    echo "-- bind/ExecStart в юнитах"
    systemctl cat "${UNITS[@]}" 2>/dev/null | redact_env | grep -E 'ExecStart|bind|--socket|RuntimeDirectory' | grep -v '^[[:space:]]*#'
    echo "-- конфиги gunicorn в проекте"
    find "$PROJECT" -maxdepth 2 -type f -name 'gunicorn*' -not -path '*/.venv/*' -not -path '*/venv/*' 2>/dev/null |
        while read -r p; do
            echo "# $p"
            grep -nE 'bind|socket|umask|user|group' "$p"
        done
    echo "-- права сокетов"
    {
        systemctl cat "${UNITS[@]}" 2>/dev/null | redact_env | grep -oE '(--bind|-b)[ =]+(unix:)?/[^ ]+' |
            sed -E 's/^(--bind|-b)[ =]+(unix:)?//'
        find "$PROJECT" -maxdepth 2 -type f -name 'gunicorn*' -not -path '*/.venv/*' -not -path '*/venv/*' \
            -exec grep -hoE "bind[ =]+['\"]?(unix:)?/[^'\" ]+" {} + 2>/dev/null |
            sed -E "s/^bind[ =]+['\"]?(unix:)?//"
    } | sort -u | while read -r p; do
        stat -c '%U:%G %a %n' "$p" "$(dirname "$p")"
    done
    echo "-- слушающие сокеты gunicorn"
    ss -lxtnp 2>/dev/null | grep -iE 'gunicorn|cargo'
    return 0
}
gunicorn_info_safe() { gunicorn_info 2>&1 | redact_all; }
run_section gunicorn-bind-socket gunicorn_info_safe

run_section git-head G log -1 --format=%H
run_section git-branch G rev-parse --abbrev-ref HEAD
run_section git-status-porcelain-ignored G status --porcelain --ignored

run_section showmigrations run_as "$APP_USER" "$PROJECT" \
    timeout 300 env DJANGO_SETTINGS_MODULE=cargo.settings "${PY:-python3}" manage.py showmigrations

# Только ИМЕНА переменных окружения проекта; значения не читаются и не печатаются.
env_var_names() {
    local f="$PROJECT/.env"
    if [[ ! -r $f ]]; then
        echo "(file $f is not readable)"
        return 1
    fi
    grep -o '^[A-Za-z_][A-Za-z0-9_]*=' "$f"
    grep -oE '^export[[:space:]]+[A-Za-z_][A-Za-z0-9_]*=' "$f"
    return 0
}
run_section env-var-names env_var_names

# Только признак: значение DB_HOST пустое или нет (само значение не выводится).
db_host_state() {
    local f="$PROJECT/.env" v
    if [[ ! -r $f ]]; then
        echo "DB_HOST: unknown (file not readable)"
        return 1
    fi
    if ! grep -qE '^(export[[:space:]]+)?DB_HOST=' "$f"; then
        echo "DB_HOST: empty"
        echo "(DB_HOST is not defined at all)"
        return 0
    fi
    v=$(grep -E '^(export[[:space:]]+)?DB_HOST=' "$f" | tail -n 1 | cut -d= -f2- |
        tr -d '\r"'"'"'[:space:]')
    if [[ -n $v ]]; then
        echo "DB_HOST: set"
    else
        echo "DB_HOST: empty"
    fi
}
run_section db-host db_host_state

run_section loginctl-show-user loginctl show-user "$APP_USER"
run_section logind-KillUserProcesses \
    grep -rn KillUserProcesses /etc/systemd/logind.conf /etc/systemd/logind.conf.d
run_section systemctl-version bash -c 'systemctl --version | head -n 1'
if [[ -n $APP_UID ]]; then
    run_section cgroup-controllers \
        cat "/sys/fs/cgroup/user.slice/user-$APP_UID.slice/user@$APP_UID.service/cgroup.controllers"
else
    run_section cgroup-controllers printf '(uid of %s is unknown)\n' "$APP_USER"
fi
run_section df df -h
run_section free free -m

# Архив неотслеживаемых/игнорируемых миграций приложений (app/migrations/*.py).
collect_migrations() {
    local list="$WORK/migrations.list" n
    {
        G ls-files --others --ignored --exclude-standard -- '*/migrations/*.py'
        G ls-files --others --exclude-standard -- '*/migrations/*.py'
        G ls-files -m -- '*/migrations/*.py'
    } 2>&1 | grep -E '^[A-Za-z0-9_]+/migrations/[^/]+\.py$' | sort -u >"$list"
    n=$(wc -l <"$list")
    echo "files: $n"
    cat "$list"
    if [[ $n -gt 0 ]]; then
        tar -cf "$WORK/migrations.tar" -C "$PROJECT" -T "$list"
    else
        head -c 10240 /dev/zero >"$WORK/migrations.tar"
        echo "(no untracked/ignored/modified migrations found; empty migrations.tar)"
    fi
}
run_section migrations-archive collect_migrations

run_raw_section pip-freeze "$WORK/pip-freeze.txt" \
    run_as "$APP_USER" "$PROJECT" "${PY:-python3}" -m pip freeze --disable-pip-version-check
run_raw_section locale-diff "$WORK/locale.diff" G diff -- locale/

# ---------------------------------------------------------------- units.txt

unit_cat() {
    systemctl cat "$1" 2>&1 | redact_all
}
CUR="$WORK/units.txt"
: >"$CUR"
for u in "${UNITS[@]}"; do
    run_section "systemctl cat $u" unit_cat "$u"
done
CUR="$INFO"

# ---------------------------------------------------------------- nginx-paths.txt

NGINX_DUMP="$WORK/nginx.dump"
tmo 60 nginx -T >"$NGINX_DUMP" 2>&1 || echo "(nginx -T failed or nginx not installed)" >>"$NGINX_DUMP"

# Строки listen/server_name и адреса бэкенда блоков server с cargointer.kz.
nginx_cargointer_blocks() {
    awk '
        /^# configuration file / { lastfile = $0 }
        {
            line = $0; code = line; sub(/#.*/, "", code)
            if (!ins && code ~ /^[[:space:]]*server[[:space:]]*\{/) {
                ins = 1; depth = 0; buf = ""; hit = 0; file = lastfile
            }
            if (ins) {
                buf = buf line "\n"
                if (code ~ /server_name[^;]*cargointer\.kz/) hit = 1
                n = gsub(/\{/, "{", code); m = gsub(/\}/, "}", code); depth += n - m
                if (depth <= 0) {
                    ins = 0
                    if (hit) {
                        print "--- server block (" file ")"
                        cnt = split(buf, L, "\n")
                        for (i = 1; i <= cnt; i++)
                            if (L[i] ~ /^[[:space:]]*(listen|server_name|location|proxy_pass|uwsgi_pass|fastcgi_pass|alias|root)[[:space:]]/)
                                print L[i]
                    }
                }
            }
        }
    ' "$NGINX_DUMP"
}
nginx_project_lines() {
    grep -nF -- "$PROJECT" "$NGINX_DUMP"
}
nginx_user_line() {
    grep -m1 -E '^[[:space:]]*user[[:space:]]' "$NGINX_DUMP"
}
CUR="$WORK/nginx-paths.txt"
: >"$CUR"
run_section nginx-version nginx -v
run_section nginx-user nginx_user_line
run_section nginx-cargointer-server-blocks nginx_cargointer_blocks
run_section nginx-lines-with-project-path nginx_project_lines
CUR="$INFO"

# ---------------------------------------------------------------- cron.txt

cron_root() { crontab -l 2>&1 | redact_text; }
cron_user() { crontab -u "$APP_USER" -l 2>&1 | redact_text; }
cron_d() {
    local f
    for f in /etc/crontab /etc/cron.d/*; do
        [[ -f $f ]] || continue
        echo "--- $f"
        redact_text <"$f"
    done
}
cron_refs() {
    grep -rnF -- "$PROJECT" /etc/cron* /var/spool/cron 2>/dev/null | redact_text
}
CUR="$WORK/cron.txt"
: >"$CUR"
run_section crontab-root cron_root
run_section "crontab-$APP_USER" cron_user
run_section cron.d cron_d
run_section cron-refs-to-project cron_refs
run_section list-timers systemctl list-timers --all --no-pager
CUR="$INFO"

# ---------------------------------------------------------------- архив

# Финальная страховочная очистка всех текстовых файлов (поверх очистки в разделах).
final_scrub() {
    local f=$1 filter=$2 tmp="$WORK/.scrub"
    [[ -f $f ]] || return 0
    $filter <"$f" >"$tmp" && mv "$tmp" "$f"
}
final_scrub "$WORK/info.txt" redact_all
final_scrub "$WORK/units.txt" redact_all
final_scrub "$WORK/cron.txt" redact_text
final_scrub "$WORK/nginx-paths.txt" redact_text
final_scrub "$WORK/pip-freeze.txt" scrub_urls

# Файлы, которых могло не появиться, заменяются пустыми заглушками (tar не должен падать).
for f in info.txt locale.diff pip-freeze.txt units.txt nginx-paths.txt cron.txt; do
    [[ -e $WORK/$f ]] || : >"$WORK/$f"
done
[[ -e $WORK/migrations.tar ]] || head -c 10240 /dev/zero >"$WORK/migrations.tar"

OUT_DIR=${STAGE0_OUT_DIR:-${HOME:-/root}}
mkdir -p "$OUT_DIR" 2>/dev/null
ARCHIVE="$OUT_DIR/stage0-$(date +%Y%m%d).tar.gz"
if ! tar -czf "$ARCHIVE" -C "$WORK" \
    info.txt migrations.tar locale.diff pip-freeze.txt units.txt nginx-paths.txt cron.txt; then
    echo "Не удалось создать архив $ARCHIVE" >&2
    exit 1
fi

echo "Готово: $ARCHIVE"
sha256sum "$ARCHIVE"
echo "Откройте info.txt и убедитесь, что в нём только имена переменных (без значений секретов)."
