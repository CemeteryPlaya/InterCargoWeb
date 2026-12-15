#!/usr/bin/env bash
# deploy/lib/migrate.sh — серверная проверка миграций, план, бэкап, migrate (спека «Исполнитель»,
# шаг 7). Подключается deploy/deploy.sh после common.sh, modes.sh и build.sh.
#
# Порядок (migrate_release): check-migrations (deploy/check_migrations.py --server релиза, без БД)
# → plan (migrate --plan релиза → state/run/<runid>/plan) → сторонние миграции (auto — задержка)
# → backup (только при непустом плане; prepare — всегда) → migrate. Любой провал до
# переключения — fail_before_switch: собранный релиз удаляется, current не трогается.
# Релиз с остановкой (destructive-ok в PREV..SHA или сторонние миграции в плане): auto задержан
# (5); prepare вместо задержки ставит STOP_RELEASE=1 и не применяет ни одной миграции (их
# применит finish при остановленных сервисах).
# rollback миграций не делает (шаг 5: «сборка → переключение, без миграций») — migrate_release
# вызывается только для диапазона вперёд. Дочерние процессы — с закрытым fd 9 (блокировку держит
# только исполнитель). Пароль БД — только в окружении pg_dump (не в argv, не в журнале).
set -Eeuo pipefail

# Строка плана `migrate --plan`: «app.0001_name» без отступа (операции идут с отступом).
readonly MIGRATION_PLAN_RE='^([A-Za-z_][A-Za-z0-9_]*)\.([0-9]{4}[A-Za-z0-9_]*)$'
readonly MIGRATION_APPROVE_TEXT='одобрите строкой в deploy/migration_approvals.txt через PR или исправьте миграцию'
readonly THIRD_PARTY_HELD_TEXT='задержан: миграции сторонних пакетов'

# Выход migrate_release: STOP_RELEASE — 1, если это релиз с остановкой (только prepare; auto такой
# релиз задерживает); PLAN_FILE — файл плана migrate --plan этого запуска.
STOP_RELEASE=0 PLAN_FILE=''

# server_check_migrations REL PREV SHA — шаг check-migrations: копия проверки из релиза его venv'ом
# (--server: без БД, только разрушающие и отметки). Выход ≠ 0 → релиз удалён, 2 refused
# (stderr проверки — в журнал и Telegram). auto и в PREV..SHA есть destructive-ok → релиз
# удалён, 5 held (страховка к шагу hold).
server_check_migrations() {
    local rel=$1 prev=$2 sha=$3 err rc=0
    inprogress_step check-migrations
    # stdout проверки — в журнал, stderr — в переменную (для журнала и сообщения).
    err=$( (cd "$rel" && env DJANGO_SETTINGS_MODULE=cargo.settings "$rel/.venv/bin/python" \
        "$rel/deploy/check_migrations.py" --server --base "$prev" --head "$sha" 9>&- 2>&1 >>"$LOG")) || rc=$?
    if [[ -n $err ]]; then
        log "check_migrations.py --server (выход $rc):"$'\n'"$err"
    fi
    if ((rc != 0)); then
        extra_line "check_migrations.py --server ${prev:0:7}..${sha:0:7} (выход $rc):"$'\n'"${err:-(нет вывода)}"
        fail_before_switch refused "$MIGRATION_APPROVE_TEXT"
    fi
    if [[ $MODE == auto ]] && range_has_destructive_ok "$prev" "$sha"; then
        extra_line "$HOLD_HOWTO"
        fail_before_switch held "задержан: в ${prev:0:7}..${sha:0:7} есть миграция с отметкой destructive-ok (ручной релиз)"
    fi
    status_step check-migrations ok
}

# migration_plan REL — строки «app.migration» из `manage migrate --plan` релиза (stdout).
# «No planned migration operations.» → пусто. Сбой команды или неразобранный вывод — выход 1.
migration_plan() {
    local rel=$1 out line found=0 none=0
    out=$(manage "$rel" migrate --plan) || return 1
    log "migrate --plan:"$'\n'"$out"
    while IFS= read -r line; do
        line=${line%$'\r'}
        if [[ $line =~ $MIGRATION_PLAN_RE ]]; then
            printf '%s\n' "$line"
            found=1
        elif [[ $line == *'No planned migration operations.'* ]]; then
            none=1
        fi
    done <<<"$out"
    if ((found == 0 && none == 0)); then
        log 'migrate --plan: в выводе нет ни миграций, ни «No planned migration operations.»'
        return 1
    fi
    return 0
}

# local_apps REL — каталоги верхнего уровня релиза с migrations/__init__.py (по строке).
local_apps() {
    local f app
    for f in "$1"/*/migrations/__init__.py; do
        [[ -f $f ]] || continue
        app=${f%/migrations/__init__.py}
        printf '%s\n' "${app##*/}"
    done
    return 0
}

# plan_third_party PLAN REL — строки файла плана PLAN, чьё приложение не локальное для REL.
plan_third_party() {
    local plan=$1 rel=$2 locals line
    locals=$(local_apps "$rel")
    while IFS= read -r line; do
        [[ -n $line ]] || continue
        if ! grep -Fqx -- "${line%%.*}" <<<"$locals"; then
            printf '%s\n' "$line"
        fi
    done <"$plan"
    return 0
}

# rotate_dumps OWN — удалить дампы backups/*.dump старше DUMP_MAX_AGE_DAYS сверх DUMP_KEEP
# последних (по времени изменения); OWN (дамп этого запуска) не удаляется и не считается.
rotate_dumps() {
    local own=$1 keep age cutoff n=0 ts path
    keep=$(conf_num DUMP_KEEP 5)
    keep=${keep%%.*}
    age=$(conf_num DUMP_MAX_AGE_DAYS 30)
    age=${age%%.*}
    cutoff=$(($(date +%s) - age * 86400))
    while read -r ts path; do
        if [[ -z $path || $path == "$own" ]]; then
            continue
        fi
        n=$((n + 1))
        if ((n <= keep)) || ((${ts%%.*} >= cutoff)); then
            continue
        fi
        log "бэкап: удаляется старый дамп ${path##*/}"
        rm -f -- "$path" || log "не удалось удалить ${path##*/}"
    done < <(find "$BASE/backups" -mindepth 1 -maxdepth 1 -type f -name '*.dump' -printf '%T@ %p\n' 2>/dev/null |
        sort -rn)
    return 0
}

# backup_db — шаг backup: место в backups/ ≥ max(2 × последний дамп, MIN_FREE_KB_BACKUP), иначе
# провал до миграций (3); pg_dump -Fc по DB_* из shared/.env (пустой DB_HOST — без -h, вход по
# peer) в backups/<UTC>-<short>.dump.partial с umask 077, после успеха — mv в <UTC>-<short>.dump
# (600); обрывки *.dump.partial прошлых запусков удаляются в начале шага; затем ротация.
backup_db() {
    local dir="$BASE/backups" free min need last size last_kb=0 file part host port user db pw stale
    local args=()
    inprogress_step backup
    if ! mkdir -p "$dir" || ! chmod 700 "$dir"; then
        fail_before_switch not-deployed "бэкап: каталог $dir недоступен"
    fi
    # Обрывки прерванных запусков (*.dump.partial) — не дампы: удаляются до проверки места.
    while IFS= read -r stale; do
        [[ -n $stale ]] || continue
        log "бэкап: удаляется обрывок прерванного дампа ${stale##*/}"
        rm -f -- "$stale" || log "не удалось удалить ${stale##*/}"
    done < <(find "$dir" -mindepth 1 -maxdepth 1 -type f -name '*.dump.partial' 2>/dev/null)
    free=$(df -Pk "$dir" 9>&- | awk 'NR == 2 { print $4 }') || free=''
    check_term
    min=$(conf_num MIN_FREE_KB_BACKUP 1048576)
    min=${min%%.*}
    last=$(find "$dir" -mindepth 1 -maxdepth 1 -type f -name '*.dump' -printf '%T@ %p\n' 2>/dev/null |
        sort -rn | awk 'NR == 1 { sub(/^[^ ]+ /, ""); print }') || last=''
    if [[ -n $last ]]; then
        size=$(stat -c %s -- "$last" 2>/dev/null) || size=0
        [[ $size =~ ^[0-9]+$ ]] || size=0
        last_kb=$(((size + 1023) / 1024))
    fi
    need=$((2 * last_kb))
    if ((need < min)); then
        need=$min
    fi
    if ! [[ $free =~ ^[0-9]+$ ]]; then
        fail_before_switch not-deployed "бэкап: не удалось узнать свободное место в $dir (df)"
    fi
    if ((free < need)); then
        fail_before_switch not-deployed "бэкап: мало места в $dir: свободно $free КБ, нужно не меньше $need КБ (2 × последний дамп $last_kb КБ, но не меньше $min КБ)"
    fi

    host=$(env_get DB_HOST)
    port=$(env_get DB_PORT)
    user=$(env_get DB_USER)
    db=$(env_get DB_NAME)
    if [[ -z $db ]]; then
        fail_before_switch not-deployed 'бэкап: в shared/.env нет DB_NAME'
    fi
    file="$dir/$(date -u +%Y%m%dT%H%M%SZ)-${SHA:0:7}.dump"
    part="$file.partial"
    args=(-Fc)
    if [[ -n $host ]]; then args+=(-h "$host"); fi
    if [[ -n $port ]]; then args+=(-p "$port"); fi
    if [[ -n $user ]]; then args+=(-U "$user"); fi
    args+=(-d "$db" -f "$part")
    pw=$(env_get DB_PASSWORD)
    log "бэкап: pg_dump -Fc базы $db → ${file##*/}"
    # pg_dump пишет в *.dump.partial: обрыв (SIGKILL/OOM/питание) не оставит файл под именем
    # готового дампа. Пароль — только в окружении pg_dump (подоболочка), не в argv и не в журнале.
    if ! (
        umask 077
        if [[ -n $pw ]]; then
            export PGPASSWORD=$pw
        fi
        exec pg_dump "${args[@]}" 9>&-
    ); then
        rm -f -- "$part"
        fail_before_switch not-deployed 'бэкап: pg_dump не удался'
    fi
    if [[ ! -s $part ]]; then
        rm -f -- "$part"
        fail_before_switch not-deployed "бэкап: дамп ${file##*/} не создан или пуст"
    fi
    chmod 600 "$part" || true
    if ! mv -f -- "$part" "$file"; then
        rm -f -- "$part"
        fail_before_switch not-deployed "бэкап: не удалось переименовать ${part##*/} в ${file##*/}"
    fi
    log "бэкап: ${file##*/} готов ($(stat -c %s -- "$file" 2>/dev/null || echo '?') байт)"
    check_term
    rotate_dumps "$file"
    status_step backup ok
}

# apply_migrations REL — шаг migrate: migrate --noinput из релиза с lock_timeout 10 с;
# провал → релиз удалён, 3 not-deployed (current не тронут; дамп шага backup остаётся).
apply_migrations() {
    local rel=$1
    inprogress_step migrate
    if ! PGOPTIONS='-c lock_timeout=10s' manage_heavy "$rel" migrate --noinput; then
        fail_before_switch not-deployed "migrate не прошёл — не выкачено, сайт работает на прежнем коде (схема могла частично измениться; дамп — в backups/)"
    fi
    status_step migrate ok
}

# migrate_release REL PREV SHA — шаг 7 для выката вперёд: проверка → план → сторонние →
# (непустой план или prepare) бэкап → (непустой план и не релиз с остановкой) migrate. Шаги
# статуса: check-migrations, plan, backup, migrate (пустой план — backup и migrate «skip»; в
# prepare backup — всегда; релиз с остановкой — migrate «skip»). Выход — STOP_RELEASE, PLAN_FILE.
migrate_release() {
    local rel=$1 prev=$2 sha=$3 plan third destr
    STOP_RELEASE=0 PLAN_FILE=''
    # Страховка: назад (rollback) проверка --server увидела бы «удаления», а миграции при откате не
    # применяются (шаг 5) — сюда такой диапазон попадать не должен.
    if [[ $MODE == rollback || -z $prev ]] || ! is_ancestor "$prev" "$sha"; then
        fail_before_switch refused "внутренняя ошибка: шаг миграций только для выката вперёд (${prev:0:7}..${sha:0:7}, режим $MODE)"
    fi
    server_check_migrations "$rel" "$prev" "$sha"

    inprogress_step plan
    plan="$STATE/run/$RUNID/plan"
    if ! mkdir -p "${plan%/*}" || ! migration_plan "$rel" >"$plan"; then
        fail_before_switch not-deployed 'migrate --plan не выполнился или его вывод не разобран'
    fi
    # shellcheck disable=SC2034  # выход migrate_release: его читает mode_prepare (modes.sh)
    PLAN_FILE=$plan
    log "план миграций: $(wc -l <"$plan") шт."
    # Миграции сторонних пакетов — релиз с остановкой: в auto не выкатывается (prepare → finish).
    third=$(plan_third_party "$plan" "$rel")
    if [[ $MODE == auto && -n $third ]]; then
        extra_line "миграции сторонних пакетов:"$'\n'"$third"
        extra_line "$HOLD_HOWTO"
        fail_before_switch held "$THIRD_PARTY_HELD_TEXT"
    fi
    # prepare: destructive-ok в диапазоне (сбой git — «есть») или сторонние — релиз с остановкой.
    if [[ $MODE == prepare ]]; then
        if [[ -n $third ]]; then
            STOP_RELEASE=1
            extra_line "миграции сторонних пакетов:"$'\n'"$third"
        fi
        if range_has_destructive_ok "$prev" "$sha"; then
            STOP_RELEASE=1
            destr=$(destructive_ok_migrations "$prev" "$sha") || destr='? (не удалось разобрать миграции диапазона)'
            extra_line "миграции с отметкой destructive-ok:"$'\n'"$destr"
        fi
        if ((STOP_RELEASE)); then
            log 'релиз с остановкой: prepare не применяет миграции (их применит finish)'
            extra_line 'релиз с остановкой: миграции не применены — их применит finish при остановленных сервисах'
        fi
    fi
    status_step plan ok

    if [[ -s $plan || $MODE == prepare ]]; then
        backup_db
    else
        inprogress_step backup
        status_step backup skip
    fi
    if [[ -s $plan && $STOP_RELEASE == 0 ]]; then
        apply_migrations "$rel"
    else
        inprogress_step migrate
        status_step migrate skip
    fi
}
