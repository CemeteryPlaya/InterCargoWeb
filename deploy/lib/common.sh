#!/usr/bin/env bash
# deploy/lib/common.sh — общая библиотека исполнителя выката (спека «Исполнитель»).
# Подключается deploy/deploy.sh; при подключении только определяет функции и константы.
#
# Глобальные переменные (задаёт deploy.sh): RUNID SHA MODE — аргументы запуска; CONF BASE STATE
# REPO ENV_FILE LOG WRAPPER — раскладка (load_config); PREVIOUS — SHA current на старте;
# EXECUTOR_SHA — из state/run/<runid>/args; CUR_STEP — текущий шаг (inprogress.step);
# STEP_REPORTED — последний шаг, о котором уже есть строка step=; TERM_REQUESTED — пришёл TERM;
# MSG_EXTRA — добавка к итоговому сообщению; INPROGRESS_EXTRA — доп. поля inprogress (abort);
# INPROGRESS_KEEP=1 — итог не удаляет state/inprogress (abort, который его не разобрал);
# MSG_QUIET=1 — итог без сообщения в Telegram; MSG_ICON — значок сообщения вместо значка кода.
set -Eeuo pipefail

readonly SHA_RE='^[0-9a-f]{40}$'
readonly STEP_ORDER=(fetch preflight direction hold build check-migrations plan backup stop-services
    migrate switch restart schedules health rollback cleanup)

CONF=${CARGOINTER_DEPLOY_CONF:-/etc/cargointer-deploy.conf}
BASE='' STATE='' REPO='' ENV_FILE='' LOG=/dev/null LOG_OFFSET=0
WRAPPER=/usr/local/bin/cargointer-deploy
RUNID='' SHA='' MODE='' PREVIOUS='' EXECUTOR_SHA='' CUR_STEP='' STEP_REPORTED=''
TERM_REQUESTED=0 FINISHING=0 MSG_EXTRA='' INPROGRESS_KEEP=0 MSG_QUIET=0 MSG_ICON=''
INPROGRESS_EXTRA=()

# --------------------------------------------------------------------------------------
# Конфиг и журнал
# --------------------------------------------------------------------------------------

# conf_get KEY DEFAULT — последняя строка KEY= конфига, иначе DEFAULT (как в обёртке).
conf_get() {
    local line=''
    if [[ -r $CONF ]]; then
        line=$(grep -E "^$1=" "$CONF" | tail -n 1) || true
    fi
    line=${line%$'\r'}
    if [[ -n $line ]]; then
        printf '%s\n' "${line#*=}"
    else
        printf '%s\n' "${2-}"
    fi
}

# conf_num KEY DEFAULT — числовой ключ (целое или десятичное); мусор → DEFAULT.
conf_num() {
    local v
    v=$(conf_get "$1" "$2")
    if [[ $v =~ ^[0-9]+([.][0-9]+)?$ ]]; then
        printf '%s\n' "$v"
    else
        printf '%s\n' "$2"
    fi
}

# load_config — раскладка из конфига; весь вывод исполнителя — в shared/logs/deploy.log.
load_config() {
    CONF=${CARGOINTER_DEPLOY_CONF:-/etc/cargointer-deploy.conf}
    BASE=$(conf_get BASE '')
    BASE=${BASE%/}
    WRAPPER=$(conf_get WRAPPER /usr/local/bin/cargointer-deploy)
    LOG=/dev/null
    if [[ -n $BASE ]]; then
        STATE=$BASE/state
        REPO=$BASE/repo.git
        ENV_FILE=$BASE/shared/.env
        if [[ -d $BASE/shared/logs ]] && { : >>"$BASE/shared/logs/deploy.log"; } 2>/dev/null; then
            LOG=$BASE/shared/logs/deploy.log
        fi
    fi
    exec >>"$LOG" 2>&1
    LOG_OFFSET=$(wc -c <"$LOG" 2>/dev/null) || LOG_OFFSET=0
    LOG_OFFSET=${LOG_OFFSET//[^0-9]/}
    # Строки Telegram и grep -P — по символам UTF-8 при любой локали юнита.
    export LC_ALL=C.UTF-8
}

# log MSG... — строка журнала с меткой времени и runid.
log() {
    printf '%s deploy[%s]: %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "${RUNID:-?}" "$*" >>"$LOG" 2>/dev/null || true
}

# run_log_tail N — последние N строк журнала, записанных этим запуском.
run_log_tail() {
    [[ -f $LOG ]] || return 0
    tail -c "+$((${LOG_OFFSET:-0} + 1))" "$LOG" | tail -n "$1" || true
}

# --------------------------------------------------------------------------------------
# .env — копия разбора обёртки.
# keep in sync with deploy/cargointer-deploy: unescape_dq, unescape_sq, ENV_*_RE,
# env_parse_line, env_get скопированы оттуда дословно. Обёртка ставится отдельно
# (/usr/local/bin), исполнитель работает из извлечённого deploy/ коммита — подключить одно
# из другого нельзя. Расхождение ловит тест t_exec_env_get_matches_wrapper.
# --------------------------------------------------------------------------------------

# unescape_dq S → REPLY: экранирование в "…" как у python-dotenv: \\ \' \" \a \b \f \n \r \t \v;
# прочие «\x» остаются как есть.
unescape_dq() {
    local s=$1 out='' i c
    for ((i = 0; i < ${#s}; i++)); do
        c=${s:i:1}
        if [[ $c == \\ ]] && ((i + 1 < ${#s})); then
            case ${s:i+1:1} in
                \\) c=\\ ;;
                \') c=\' ;;
                \") c=\" ;;
                a) c=$'\a' ;;
                b) c=$'\b' ;;
                f) c=$'\f' ;;
                n) c=$'\n' ;;
                r) c=$'\r' ;;
                t) c=$'\t' ;;
                v) c=$'\v' ;;
                *) c=\\${s:i+1:1} ;;
            esac
            i=$((i + 1))
        fi
        out+=$c
    done
    REPLY=$out
}

# unescape_sq S → REPLY: в '…' python-dotenv раскрывает только \\ и \'.
unescape_sq() {
    local s=$1 out='' i c
    for ((i = 0; i < ${#s}; i++)); do
        c=${s:i:1}
        if [[ $c == \\ ]] && [[ ${s:i+1:1} == [\\\'] ]]; then
            c=${s:i+1:1}
            i=$((i + 1))
        fi
        out+=$c
    done
    REPLY=$out
}

# env_parse_line LINE → EP_NAME, EP_VALUE, EP_RAW; 1 — строка не присваивание.
# Правила python-dotenv (так .env читает Django, cargo/settings.py): отступ, «export» с
# пробелами, пробелы вокруг «=»; "…"/'…' — до парной кавычки (хвост строки, в том числе
# комментарий, отбрасывается), с экранированием dotenv; без кавычек — срезается « #…» и
# хвостовые пробелы. EP_RAW — всё после «=» (без \r и крайних пробелов) для защитной маски.
# Не поддерживаются: многострочные значения в кавычках (незакрытая кавычка — значение до конца
# строки) и подстановка ${VAR}.
readonly ENV_ASSIGN_RE='^[[:space:]]*(export[[:space:]]+)?([^=#[:space:]]+)[[:space:]]*=[[:space:]]*(.*)$'
readonly ENV_DQ_RE='^"((\\"|[^"])*)"'
readonly ENV_SQ_RE="^'((\\\\'|[^'])*)'"
# shellcheck disable=SC2034  # EP_RAW — часть дословной копии; в обёртке он нужен маске секретов
env_parse_line() {
    local line=${1%$'\r'} rest
    [[ $line =~ $ENV_ASSIGN_RE ]] || return 1
    EP_NAME=${BASH_REMATCH[2]}
    rest=${BASH_REMATCH[3]}
    rest=${rest%"${rest##*[![:space:]]}"}
    EP_RAW=$rest
    if [[ $rest =~ $ENV_DQ_RE ]]; then
        unescape_dq "${BASH_REMATCH[1]}"
        EP_VALUE=$REPLY
    elif [[ $rest =~ $ENV_SQ_RE ]]; then
        unescape_sq "${BASH_REMATCH[1]}"
        EP_VALUE=$REPLY
    elif [[ $rest == [\"\']* ]]; then
        EP_VALUE=${rest:1}
    else
        if [[ $rest =~ [[:space:]]+# ]]; then
            rest=${rest%%"${BASH_REMATCH[0]}"*}
        fi
        EP_VALUE=${rest%"${rest##*[![:space:]]}"}
    fi
    return 0
}

# env_get NAME — значение из shared/.env по правилам python-dotenv; последняя строка NAME — главная.
env_get() {
    local line value=''
    if [[ -r $ENV_FILE ]]; then
        while IFS= read -r line || [[ -n $line ]]; do
            if env_parse_line "$line" && [[ $EP_NAME == "$1" ]]; then
                value=$EP_VALUE
            fi
        done <"$ENV_FILE"
    fi
    printf '%s\n' "$value"
}

# --------------------------------------------------------------------------------------
# Состояние и статус
# --------------------------------------------------------------------------------------

# state_path FILE — абсолютный путь как есть, иначе файл в state/.
state_path() {
    if [[ $1 == /* ]]; then
        printf '%s\n' "$1"
    else
        printf '%s\n' "$STATE/$1"
    fi
}

# state_write FILE key=value... — файл состояния целиком из этих строк, атомарно (tmp + mv).
state_write() {
    local f kv
    f=$(state_path "$1")
    shift
    for kv in "$@"; do
        if [[ $kv != *=* || $kv == *$'\n'* ]]; then
            log "state_write $f: неверная строка $(printf '%q' "$kv")"
            return 1
        fi
    done
    if (($#)); then printf '%s\n' "$@"; fi >"$f.tmp"
    mv -f "$f.tmp" "$f"
}

# state_get FILE KEY — значение key= файла состояния (нет/нечитаемый — пусто).
state_get() {
    local f v=''
    f=$(state_path "$1")
    if [[ -r $f ]]; then
        v=$(sed -n "s/^$2=//p" "$f" 2>/dev/null | tail -n 1) || true
    fi
    printf '%s\n' "$v"
}

# inprogress_write — state/inprogress из глобальных переменных (+ INPROGRESS_EXTRA).
inprogress_write() {
    state_write inprogress "pid=$$" "sha=$SHA" "previous=$PREVIOUS" "mode=$MODE" "step=$CUR_STEP" \
        "executor_sha=$EXECUTOR_SHA" "runid=$RUNID" "${INPROGRESS_EXTRA[@]}"
}

# status_step NAME ok|fail|skip — строка шага в state/status.<runid>.
status_step() {
    if ! [[ $1 =~ ^[a-z-]+$ && $2 =~ ^(ok|fail|skip)$ ]]; then
        log "status_step: неверные аргументы «$1» «$2»"
        return 0
    fi
    printf 'step=%s %s\n' "$1" "$2" >>"$STATE/status.$RUNID"
    STEP_REPORTED=$1
}

# status_result CODE WORD — итоговая строка в state/status.<runid>.
status_result() {
    printf 'result=%s %s\n' "$1" "$2" >>"$STATE/status.$RUNID"
}

# inprogress_step STEP — TERM? → итог 4; иначе «step=<предыдущий> ok», inprogress.step=STEP
# (пишется ДО начала шага).
inprogress_step() {
    check_term
    if [[ -n $CUR_STEP && $STEP_REPORTED != "$CUR_STEP" ]]; then
        status_step "$CUR_STEP" ok
    fi
    CUR_STEP=$1
    inprogress_write
    log "шаг $1"
}

# step_index STEP — номер шага в STEP_ORDER (нет — выход 1).
step_index() {
    local i
    for i in "${!STEP_ORDER[@]}"; do
        if [[ ${STEP_ORDER[i]} == "$1" ]]; then
            printf '%s\n' "$i"
            return 0
        fi
    done
    return 1
}

# step_at_or_after_switch STEP — 0, если на шаге STEP переключение могло уже произойти
# (switch и позже), иначе 1 (в том числе abort и неизвестный шаг).
step_at_or_after_switch() {
    local i s
    i=$(step_index "$1") || return 1
    s=$(step_index switch)
    ((i >= s))
}

# check_term — пришёл TERM: текущая команда шага уже доработала; дальше не идём —
# inprogress сохраняется, итог 4 interrupted, без отката.
check_term() {
    [[ $TERM_REQUESTED == 1 ]] || return 0
    inprogress_write || true
    finish_with 4 interrupted "прерван сигналом TERM на шаге ${CUR_STEP:-?}"
}

# --------------------------------------------------------------------------------------
# Сообщения
# --------------------------------------------------------------------------------------

# notify TEXT — Telegram через обёртку (фильтр секретов и обрезка там); сбой — только журнал.
notify() {
    if ! printf '%s' "$1" | /bin/bash "$WRAPPER" --notify 9>&- >/dev/null 2>&1; then
        log "уведомление не передано обёртке $WRAPPER"
    fi
    return 0
}

# release_version SHA — APP_VERSION релиза (каталог релиза, иначе коммит в repo.git).
release_version() {
    local f="$BASE/releases/$1/cargo/settings.py" text='' v=''
    if [[ -f $f ]]; then
        text=$(<"$f")
    else
        text=$(git_repo show "$1:cargo/settings.py" 2>/dev/null) || text=''
    fi
    v=$(grep -m 1 -oP "^APP_VERSION = '\K[^']+" <<<"$text") || v=''
    printf '%s\n' "$v"
}

# final_message ICON TITLE [with_log] — итоговое сообщение: заголовок, версия, короткий SHA,
# коммиты previous..sha (≤ 15; назад — sha..previous под заголовком «откатываются:»), MSG_EXTRA;
# with_log=1 — шаг и 20 строк журнала запуска; строка об устаревшей обёртке, если она отличается
# от версии коммита исполнителя.
final_message() {
    local icon=$1 title=$2 with_log=${3:-0} msg ver lines
    ver=$(release_version "$SHA")
    msg="$icon $title"$'\n'"версия ${ver:-?} · ${SHA:0:7} · режим $MODE"
    if [[ -n $PREVIOUS && $PREVIOUS != "$SHA" ]]; then
        if is_ancestor "$SHA" "$PREVIOUS"; then
            # Назад: previous..sha пуст — перечисляем то, что откатывается.
            lines=$(git_repo log --format='• %s' -n 15 "$SHA..$PREVIOUS" 2>/dev/null) || lines=''
            if [[ -n $lines ]]; then
                msg+=$'\n'"откатываются:"$'\n'"$lines"
            fi
        else
            lines=$(git_repo log --format='• %s' -n 15 "$PREVIOUS..$SHA" 2>/dev/null) || lines=''
            if [[ -n $lines ]]; then
                msg+=$'\n'"$lines"
            fi
        fi
    fi
    if [[ -n $MSG_EXTRA ]]; then
        msg+=$'\n'"$MSG_EXTRA"
    fi
    if [[ $with_log == 1 ]]; then
        msg+=$'\n'"шаг: ${CUR_STEP:-?}"$'\n'"журнал (последние 20 строк):"$'\n'"$(run_log_tail 20)"
    fi
    if ! cmp -s "$STATE/run/$RUNID/deploy/cargointer-deploy" "$WRAPPER"; then
        msg+=$'\n'"обёртка на сервере устарела — переустановите (SETUP.txt, раздел «Обёртка»)"
    fi
    notify "$msg"
}

# extra_line TEXT — добавить строку(и) к итоговому сообщению.
extra_line() {
    MSG_EXTRA+="${MSG_EXTRA:+$'\n'}$1"
}

# deferred_timer_stop — снять таймер(ы) повтора отложенного выката. Только .timer: .service —
# обёртка текущего запуска (тик), её не трогаем. Сбой — журнал.
deferred_timer_stop() {
    if ! XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)} \
        systemctl --user stop 'cargointer-deferred-*.timer' 9>&-; then
        log 'systemctl --user stop cargointer-deferred-*.timer не удался'
    fi
    return 0
}

# deferred_settle WORD — снятие отсрочки (спека 5.7 (а)) в итоге любого запуска: нет
# state/deferred — сразу выход. Снимается (таймер, state/deferred; запомнить
# «last=<D> <время> own|other» в state/deferred.last), если SHA запуска == D и итог не
# arrival-busy (в том числе superseded, deferred-expired, interrupted) — own, или запуск изменил
# current (sha_of_current ≠ PREVIOUS) — other. Прочие итоги других SHA отсрочку D не трогают —
# так же и отставший тик (б′): его SHA ≠ D, current не менялся. Неверный sha= — файл и таймер
# снимаются.
deferred_settle() {
    local word=$1 d kind=own
    [[ -f $STATE/deferred ]] || return 0
    d=$(state_get deferred sha)
    if ! [[ $d =~ $SHA_RE ]]; then
        log 'state/deferred без верного sha= — удаляется, таймер повтора снимается'
        deferred_timer_stop
        rm -f "$STATE/deferred" || true
        return 0
    fi
    if [[ $d == "$SHA" ]]; then
        [[ $word != arrival-busy ]] || return 0
    elif [[ $(sha_of_current) == "$PREVIOUS" ]]; then
        return 0
    else
        kind=other
    fi
    log "отсрочка выката ${d:0:7} снимается (итог $word, $kind)"
    deferred_timer_stop
    state_write deferred.last "last=$d $(date +%s) $kind" || log 'state/deferred.last не записан'
    rm -f "$STATE/deferred" || log 'state/deferred не удалён'
    return 0
}

# finish_with CODE WORD TEXT — итог: строка шага, result=, журнал, снятие отсрочки
# (deferred_settle), сообщение (MSG_QUIET=1 — без него; MSG_ICON — свой значок), inprogress
# удаляется (кроме interrupted — его разбирают --boot-check и abort — и INPROGRESS_KEEP=1),
# выход с CODE. Итоги отсрочки (arrival-busy, superseded, deferred-expired) — без хвоста журнала,
# незавершённый шаг — skip.
finish_with() {
    local code=$1 word=$2 text=${3-} res=fail icon with_log=0
    if [[ $code != 4 ]]; then
        check_term
    fi
    if [[ $FINISHING == 1 ]]; then
        log "повторный итог $code $word проигнорирован"
        exit "$code"
    fi
    FINISHING=1
    # Тихость и значок выставляют только итоги отсрочки; вложенный итог (4 interrupted из
    # check_term) их не наследует — он сообщается всегда.
    case $word in
        arrival-busy | superseded | deferred-expired) ;;
        *) MSG_QUIET=0 MSG_ICON='' ;;
    esac
    case $code in
        0 | 5 | 6) res=ok ;;
    esac
    case $word in
        arrival-busy | superseded | deferred-expired) res=skip ;;
    esac
    if [[ -n $CUR_STEP && $STEP_REPORTED != "$CUR_STEP" ]]; then
        status_step "$CUR_STEP" "$res"
    fi
    status_result "$code" "$word"
    if [[ -n $text ]]; then
        log "$text"
    fi
    log "итог: result=$code $word"
    deferred_settle "$word" || true
    case $code in
        0) icon='✅' ;;
        2) icon='⛔' with_log=1 ;;
        3) icon='⚠️' with_log=1 ;;
        4) icon='🛑' with_log=1 ;;
        5) icon='⏸' ;;
        6) icon='📦' ;;
        *) icon='❔' with_log=1 ;;
    esac
    case $word in
        arrival-busy | superseded | deferred-expired) with_log=0 ;;
    esac
    icon=${MSG_ICON:-$icon}
    if [[ $MSG_QUIET == 1 ]]; then
        log 'итоговое сообщение не отправляется (тихий итог)'
    else
        final_message "$icon" "${text:-$word}" "$with_log" || true
    fi
    if [[ $word == interrupted ]]; then
        inprogress_write || true
    elif [[ $INPROGRESS_KEEP != 1 ]]; then
        rm -f "$STATE/inprogress"
    fi
    exit "$code"
}

# --------------------------------------------------------------------------------------
# Django
# --------------------------------------------------------------------------------------

# manage REL ARGS... — manage.py релиза его venv'ом, всегда с DJANGO_SETTINGS_MODULE=cargo.settings.
# fd 9 (блокировка) закрыт: python может пережить шаг, блокировку держит только исполнитель.
manage() {
    local rel=$1
    shift
    (cd "$rel" && env DJANGO_SETTINGS_MODULE=cargo.settings "$rel/.venv/bin/python" "$rel/manage.py" "$@" 9>&-)
}

# manage_heavy REL ARGS... — то же с пониженным приоритетом CPU и диска.
manage_heavy() {
    local rel=$1
    shift
    (cd "$rel" && nice -n 10 ionice -c3 env DJANGO_SETTINGS_MODULE=cargo.settings \
        "$rel/.venv/bin/python" "$rel/manage.py" "$@" 9>&-)
}

# deployed_add SHA — дописать SHA в state/deployed (только дописывается; повтор не дублируется).
deployed_add() {
    if in_deployed "$1"; then
        return 0
    fi
    printf '%s\n' "$1" >>"$STATE/deployed"
}

# --------------------------------------------------------------------------------------
# git
# --------------------------------------------------------------------------------------

git_repo() {
    git -C "$REPO" -c core.quotePath=false "$@"
}

# sha_of_current — SHA релиза, на который указывает current (basename readlink); нет — пусто.
sha_of_current() {
    local t
    if [[ -L $BASE/current ]]; then
        t=$(readlink "$BASE/current") || t=''
        t=${t%/}
        t=${t##*/}
        if [[ $t =~ $SHA_RE ]]; then
            printf '%s\n' "$t"
        fi
    fi
    return 0
}

# is_ancestor A B — A предок B (или A == B).
is_ancestor() {
    git_repo merge-base --is-ancestor "$1" "$2" 2>/dev/null
}

# in_first_parent SHA — SHA в first-parent истории origin/main (список читается целиком:
# grep -q в конвейере под pipefail дал бы ложный отказ из-за SIGPIPE у git).
in_first_parent() {
    local list
    list=$(git_repo rev-list --first-parent refs/remotes/origin/main) || return 1
    grep -Fqx -- "$1" <<<"$list"
}

# in_deployed SHA — SHA прошёл проверку жизни (state/deployed).
in_deployed() {
    [[ -f $STATE/deployed ]] && grep -Fqx -- "$1" "$STATE/deployed"
}

# added_migrations FROM TO — «app.name» миграций, добавленных в FROM..TO (сбой git — выход 1).
# Миграция — как у Django и check_migrations._is_migration_file: <pkg>/migrations/<name>.py, где
# name без «/» и не начинается с «_» или «~». --no-renames: переименованная (git mv + правка)
# миграция — тоже «добавлена».
added_migrations() {
    local out f app name
    out=$(git_repo diff --no-renames --diff-filter=A --name-only "$1" "$2" -- '*/migrations/*.py') || return 1
    while IFS= read -r f; do
        [[ -n $f ]] || continue
        app=${f%/migrations/*}
        name=${f##*/migrations/}
        if [[ -z $app || $name == */* || $name == [_~]* ]]; then
            continue
        fi
        app=${app##*/}
        printf '%s.%s\n' "$app" "${name%.py}"
    done <<<"$out"
    return 0
}

# destructive_ok_keys SHA — ключи «app.name», чья действующая (последняя верная) отметка в
# deploy/migration_approvals.txt коммита SHA — destructive-ok (формат — check_migrations.py).
destructive_ok_keys() {
    local text
    text=$(git_repo show "$1:deploy/migration_approvals.txt" 2>/dev/null) || text=''
    awk '
        { sub(/\r$/, ""); line = $0; gsub(/^[ \t]+|[ \t]+$/, "", line) }
        line == "" || substr(line, 1, 1) == "#" { next }
        {
            n = split(line, f, /[ \t]+/)
            if (n < 3 || f[1] !~ /^[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z0-9_]+$/) next
            if (f[2] != "reviewed" && f[2] != "destructive-ok") next
            kind[f[1]] = f[2]
        }
        END { for (k in kind) if (kind[k] == "destructive-ok") print k }
    ' <<<"$text"
}

# destructive_ok_migrations FROM TO — миграции, добавленные в FROM..TO, с отметкой
# destructive-ok в коммите TO (сбой git — выход 1).
destructive_ok_migrations() {
    local added keys m
    added=$(added_migrations "$1" "$2") || return 1
    [[ -n $added ]] || return 0
    keys=$(destructive_ok_keys "$2")
    while IFS= read -r m; do
        if [[ -n $m ]] && grep -Fqx -- "$m" <<<"$keys"; then
            printf '%s\n' "$m"
        fi
    done <<<"$added"
    return 0
}

# range_has_destructive_ok FROM TO — в FROM..TO есть миграция с отметкой destructive-ok.
# Сбой git — считается «есть» (осторожная сторона: отказ отката / задержка).
range_has_destructive_ok() {
    local out
    if ! out=$(destructive_ok_migrations "$1" "$2"); then
        log "не удалось разобрать миграции ${1:0:7}..${2:0:7} — считаем, что destructive-ok есть"
        return 0
    fi
    [[ -n $out ]]
}

# manual_files FROM TO — файлы deploy/manual/, добавленные или изменённые в FROM..TO, кроме
# TEMPLATE.txt (сбой git — выход 1). --no-renames (как check_migrations.manual_changed):
# переименованный (git mv + правка) файл — «добавлен», иначе он был бы R и выпал из фильтра.
manual_files() {
    local out f
    out=$(git_repo diff --no-renames --name-only --diff-filter=AM "$1" "$2" -- deploy/manual/) || return 1
    while IFS= read -r f; do
        if [[ -n $f && $f != deploy/manual/TEMPLATE.txt ]]; then
            printf '%s\n' "$f"
        fi
    done <<<"$out"
    return 0
}
