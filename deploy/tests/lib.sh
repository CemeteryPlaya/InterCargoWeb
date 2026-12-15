#!/usr/bin/env bash
# Bash-стенд выката: фикстуры, утверждения и общий сигнальный крючок стабов.
#
# Подключается раннером deploy/tests/test_deploy.sh (вместе с t_*.sh) и — копией
# $STUB_DIR/lib.sh — каждым стабом из deploy/tests/stubs/. При подключении ничего не
# выполняет и опции оболочки не меняет; все функции безопасны под `set -Eeuo pipefail`.
#
# Мир теста (world_new, его вызывает раннер перед каждым тестом):
#   $T/origin.git      bare «GitHub»; $T/work — рабочий клон (коммиты фикстур)
#   $T/base = <BASE>   repo.git (bare-клон origin, refspec +refs/heads/main:refs/remotes/origin/main),
#                      releases/ venvs/ shared/{.env,logs/,bot.log} backups/ state/
#   $T/www/static      STATIC_LINK (ссылку создают install_current и выкат)
#   $T/deploy.conf     CARGOINTER_DEPLOY_CONF
#   $T/bin             копии стабов (chmod +x), первым в PATH
#   $T/stub = STUB_DIR calls.log, tg/, units/, sys/, applied, thirdparty, shell.<n>, ключи STUB_*
#   $T/home = HOME     .gitconfig стенда (личная git-идентичность разработчика не нужна)
#   $T/out, $T/err     stdout/stderr последнего ssh_deploy/local_deploy, $T/code — его код
#
# Ключи стабов: переменная окружения STUB_<ИМЯ> или файл $STUB_DIR/STUB_<ИМЯ> (stub_set);
# переменная главнее. Стаб systemd-run передаёт исполнителю все переменные STUB_* (кроме
# них окружение юнита чистое), так что `STUB_X=1 ssh_deploy …` доходит до стабов,
# вызванных исполнителем.

# --------------------------------------------------------------------------------------
# Общее для стабов и тестов
# --------------------------------------------------------------------------------------

# conf_value KEY [DEFAULT] — значение из $CARGOINTER_DEPLOY_CONF (последняя строка KEY=).
conf_value() {
    local key=$1 def=${2-} line=
    if [[ -n ${CARGOINTER_DEPLOY_CONF-} && -f $CARGOINTER_DEPLOY_CONF ]]; then
        line=$(grep -E "^${key}=" "$CARGOINTER_DEPLOY_CONF" | tail -n 1 || true)
    fi
    if [[ -n $line ]]; then
        printf '%s\n' "${line#*=}"
    else
        printf '%s\n' "$def"
    fi
}

# stub_knob NAME [DEFAULT] — ключ стаба: переменная окружения, иначе файл $STUB_DIR/NAME.
stub_knob() {
    local name=$1 def=${2-}
    if [[ -n ${!name+x} ]]; then
        printf '%s\n' "${!name}"
    elif [[ -n ${STUB_DIR-} && -f $STUB_DIR/$name ]]; then
        printf '%s\n' "$(<"$STUB_DIR/$name")"
    else
        printf '%s\n' "$def"
    fi
}

# _stub_join ARGS... — argv одной строкой (переводы строк → «\n», чтобы calls.log
# оставался «одна строка — один вызов»).
_stub_join() {
    local IFS=' ' s
    s="$*"
    s=${s//$'\n'/\\n}
    printf '%s' "$s"
}

# stub_log_line LINE — дописать строку в $STUB_DIR/calls.log.
stub_log_line() {
    [[ -n ${STUB_DIR-} ]] || return 0
    printf '%s\n' "$1" >>"$STUB_DIR/calls.log"
    return 0
}

# stub_counter NAME — атомарно увеличить счётчик $STUB_DIR/.count.NAME, напечатать новое значение.
stub_counter() {
    local f="$STUB_DIR/.count.$1" n
    {
        flock 7
        n=0
        [[ -f $f ]] && n=$(<"$f")
        n=$((n + 1))
        printf '%s\n' "$n" >"$f"
    } 7>>"$STUB_DIR/.lock"
    printf '%s\n' "$n"
}

# stub_base — <BASE> из конфига.
stub_base() {
    conf_value BASE
}

# stub_inprogress_pid — pid= из <BASE>/state/inprogress (пусто, если файла нет).
stub_inprogress_pid() {
    local f
    f="$(stub_base)/state/inprogress"
    [[ -f $f ]] || return 0
    sed -n 's/^pid=//p' "$f" | head -n 1
}

# stub_mono_us — CLOCK_MONOTONIC в мкс (первое поле /proc/uptime × 10⁶).
stub_mono_us() {
    local up frac
    read -r up _ </proc/uptime
    frac=${up#*.}
    [[ $up == *.* ]] || frac=0
    frac=${frac}000000
    printf '%s\n' "$(( ${up%.*} * 1000000 + 10#${frac:0:6} ))"
}

# stub_fire_nth KEY SIGNAL NTH DESC — на NTH-м вызове с этим KEY послать SIGNAL pid из
# state/inprogress и записать в calls.log «SIGNAL <сигнал> pid=<pid> (<DESC>)».
# Возврат 0 — сигнал отправлен (или pid не найден) на этом вызове, 1 — не этот вызов.
stub_fire_nth() {
    local key=$1 sig=$2 nth=${3:-1} desc=$4 n pid
    n=$(stub_counter "hit.$key")
    [[ $n == "$nth" ]] || return 1
    pid=$(stub_inprogress_pid)
    if [[ -z $pid ]]; then
        stub_log_line "SIGNAL $sig skipped: нет pid в state/inprogress ($desc)"
        return 0
    fi
    stub_log_line "SIGNAL $sig pid=$pid ($desc)"
    kill -s "$sig" "$pid" 2>/dev/null || stub_log_line "SIGNAL $sig pid=$pid не доставлен"
    return 0
}

# stub_signal_hook NAME ARGV... — первая строка каждого стаба:
#   1) пишет вызов в calls.log: «NAME [$STUB_LOG_EXTRA] argv» (поля окружения стаб передаёт
#      префиксом: `STUB_LOG_EXTRA="DSM=…" stub_signal_hook venv-python "$@"`);
#   2) общий сигнальный крючок: STUB_SIGNAL_ON='<имя стаба>[:<ERE по argv>]',
#      STUB_SIGNAL=HUP|TERM|KILL (по умолчанию KILL), STUB_SIGNAL_SLEEP=<с> (по умолчанию 0):
#      при первом совпадении шлёт сигнал pid из state/inprogress, спит и возвращается —
#      стаб продолжает обычную работу.
stub_signal_hook() {
    local name=$1 args on want ere=
    shift
    args=$(_stub_join "$@")
    stub_log_line "$name${STUB_LOG_EXTRA:+ $STUB_LOG_EXTRA}${args:+ $args}"
    on=$(stub_knob STUB_SIGNAL_ON)
    [[ -n $on ]] || return 0
    want=${on%%:*}
    [[ $on == *:* ]] && ere=${on#*:}
    [[ $want == "$name" ]] || return 0
    if [[ -n $ere ]] && ! [[ $args =~ $ere ]]; then
        return 0
    fi
    if stub_fire_nth signal "$(stub_knob STUB_SIGNAL KILL)" 1 "$name $args"; then
        sleep "$(stub_knob STUB_SIGNAL_SLEEP 0)"
    fi
    return 0
}

# --------------------------------------------------------------------------------------
# Тесты: провал и утверждения
# --------------------------------------------------------------------------------------

# fail MSG — провал теста. Причина (первая) — в $TEST_FAIL_FILE (раннер печатает её в
# строке FAIL). Из подоболочки ($(…), (…)) главный процесс теста тоже завершается (USR1).
fail() {
    local msg="$*"
    msg=${msg//$'\n'/ | }
    printf 'FAIL: %s\n' "$msg" >&2
    if [[ -n ${TEST_FAIL_FILE-} && ! -s $TEST_FAIL_FILE ]]; then
        printf '%s\n' "$msg" >"$TEST_FAIL_FILE"
    fi
    if [[ -n ${TEST_MAIN_PID-} && $BASHPID != "$TEST_MAIN_PID" ]]; then
        kill -USR1 "$TEST_MAIN_PID" 2>/dev/null || true
    fi
    exit 1
}

# _short FILE — начало файла одной строкой (для сообщений о провале).
_short() {
    local s=
    [[ -f $1 ]] && s=$(head -c 300 "$1")
    s=${s//$'\n'/ | }
    printf '%s' "${s:-<пусто>}"
}

assert_eq() {
    [[ $1 == "$2" ]] || fail "ожидалось «$1», получено «$2»${3:+ ($3)}"
    return 0
}

# assert_code EXPECTED — код выхода ПРЕДЫДУЩЕЙ команды (вызывать сразу после неё).
assert_code() {
    local rc=$?
    [[ $rc == "$1" ]] ||
        fail "код выхода $rc, ожидался $1${2:+ ($2)}; out: $(_short "${T-}/out"); err: $(_short "${T-}/err")"
    return 0
}

assert_file() {
    [[ -e $1 || -L $1 ]] || fail "нет файла $1"
    return 0
}

assert_no_file() {
    [[ ! -e $1 && ! -L $1 ]] || fail "файл не должен существовать: $1"
    return 0
}

# assert_link_to LINK SHA — ссылка ведёт в релиз SHA (releases/SHA или releases/SHA/static)
# и разрешается.
assert_link_to() {
    local link=$1 sha=$2 target
    [[ -L $link ]] || fail "$link — не символическая ссылка"
    target=$(readlink "$link")
    target=${target%/}
    target=${target%/static}
    [[ ${target##*/} == "$sha" ]] || fail "$link → $(readlink "$link"), ожидался релиз $sha"
    [[ -e $link ]] || fail "$link — битая ссылка ($(readlink "$link"))"
    return 0
}

assert_grep() {
    [[ -e $1 ]] || fail "assert_grep: нет файла $1"
    grep -Eq -- "$2" "$1" || fail "в $1 нет строки по /$2/; начало: $(_short "$1")"
    return 0
}

assert_no_grep() {
    [[ -e $1 ]] || return 0
    if grep -Eq -- "$2" "$1"; then
        fail "в $1 есть строка по /$2/: $(grep -E -m 1 -- "$2" "$1")"
    fi
    return 0
}

# assert_only_status_lines FILE — каждая строка FILE — строка статуса обёртки (пустой файл годится).
assert_only_status_lines() {
    local file=$1 line n=0
    local re='^(step=[a-z-]+ (ok|fail|skip)|result=[0-9] [a-z-]+)$'
    [[ -f $file ]] || fail "assert_only_status_lines: нет файла $file"
    while IFS= read -r line || [[ -n $line ]]; do
        n=$((n + 1))
        [[ $line =~ $re ]] || fail "$file:$n — не строка статуса: «$line»"
    done <"$file"
    return 0
}

# calls — журнал вызовов стабов этого теста.
calls() {
    cat "$STUB_DIR/calls.log"
}

# calls_count ERE — число строк calls.log по ERE.
calls_count() {
    grep -Ec -- "$1" "$STUB_DIR/calls.log" || true
}

# --------------------------------------------------------------------------------------
# Тесты: мир и фикстуры
# --------------------------------------------------------------------------------------

# _q CMD... — служебная команда фикстуры: вывод в $T/setup.log, сбой — провал теста.
_q() {
    "$@" >>"$T/setup.log" 2>&1 || fail "команда стенда упала: $* (см. $T/setup.log: $(tail -n 3 "$T/setup.log" | tr '\n' ' '))"
}

# _counter NAME — счётчик мира ($T/.counter.NAME), переживает подоболочки $(…).
_counter() {
    local f="$T/.counter.$1" n=0
    [[ -f $f ]] && n=$(<"$f")
    n=$((n + 1))
    printf '%s\n' "$n" >"$f"
    printf '%s\n' "$n"
}

# world_new — новый временный мир (см. шапку). Раннер вызывает его перед каждым тестом;
# повторный вызов в том же тесте ничего не делает.
world_new() {
    if [[ -n ${T-} && -f $T/.world ]]; then
        return 0
    fi
    local v
    for v in $(compgen -v STUB_); do
        unset "$v"
    done
    unset SSH_CONNECTION SSH_ORIGINAL_COMMAND SSH_CLIENT SSH_TTY DJANGO_SETTINGS_MODULE \
        GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_CONFIG_GLOBAL PGPASSWORD STATIC_ROOT \
        XDG_RUNTIME_DIR DBUS_SESSION_BUS_ADDRESS

    TESTS_DIR=${TESTS_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}
    REPO_ROOT=${REPO_ROOT:-$(cd "$TESTS_DIR/../.." && pwd)}
    export TESTS_DIR REPO_ROOT

    T=$(mktemp -d "${TMPDIR:-/tmp}/deploy-test.XXXXXX") || fail "mktemp"
    export T
    export BASE="$T/base"
    export STATIC_LINK="$T/www/static"
    export STUB_DIR="$T/stub"
    export WRAPPER="$REPO_ROOT/deploy/cargointer-deploy"
    mkdir -p "$T/home" "$T/bin" "$T/www" "$STUB_DIR/units" "$STUB_DIR/sys" "$STUB_DIR/tg" ||
        fail "mkdir мира"
    : >"$STUB_DIR/calls.log"
    : >"$T/setup.log"

    # git: своя «глобальная» конфигурация и идентичность — стенд не зависит от машины.
    export HOME="$T/home" GIT_CONFIG_NOSYSTEM=1
    export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@t
    cat >"$HOME/.gitconfig" <<'EOF'
[user]
	name = t
	email = t@t
[init]
	defaultBranch = main
[safe]
	directory = *
[advice]
	detachedHead = false
[core]
	autocrlf = false
EOF

    _q git init -q --bare "$T/origin.git"
    _q git clone -q "$T/origin.git" "$T/work"
    _q git -C "$T/work" symbolic-ref HEAD refs/heads/main

    mkdir -p "$BASE" || fail "mkdir BASE"
    _q git clone -q --bare "$T/origin.git" "$BASE/repo.git"
    _q git -C "$BASE/repo.git" config remote.origin.fetch '+refs/heads/main:refs/remotes/origin/main'
    mkdir -p "$BASE/releases" "$BASE/venvs" "$BASE/shared/logs" "$BASE/backups" "$BASE/state" ||
        fail "mkdir раскладки"
    # Режимы раскладки — явно, а не от umask вызывающего: под непривилегированным
    # пользователем (su, pam_umask при USERGROUPS_ENAB) umask бывает 0002, и <BASE>,
    # releases/ получались 775 — стаб curl тогда отдаёт статике 403.
    chmod 755 "$BASE" "$BASE/releases"
    chmod 700 "$BASE/state" "$BASE/backups"
    chmod 750 "$BASE/shared/logs"
    cat >"$BASE/shared/.env" <<'EOF'
DJANGO_SECRET_KEY=stand-secret-key-0001
TELEGRAM_BOT_TOKEN=tg-secret-123
DEPLOY_NOTIFY_CHAT_ID=42
CANONICAL_SITE_URL=https://cargointer.kz
DB_NAME=cargo
DB_USER=cargo
DB_PASSWORD=pg-pass-456
DB_HOST=127.0.0.1
DB_PORT=5432
EOF
    chmod 600 "$BASE/shared/.env"
    : >"$BASE/shared/bot.log"

    cat >"$T/deploy.conf" <<EOF
BASE=$BASE
STATIC_LINK=$STATIC_LINK
PYTHON_BIN=$T/bin/python3
WRAPPER=$WRAPPER
POLL_INTERVAL=0.2
LOCK_WAIT_SECONDS=2
HEALTH_TIMEOUT=2
HEALTH_SETTLE=0
BOOT_RETRY_SLEEP=0
EOF
    export CARGOINTER_DEPLOY_CONF="$T/deploy.conf"

    # Стабы копируются: исходники могут быть 100644 и смонтированы только для чтения.
    cp "$TESTS_DIR"/stubs/* "$T/bin/" || fail "копирование стабов"
    chmod +x "$T/bin"/*
    cp "$TESTS_DIR/lib.sh" "$STUB_DIR/lib.sh" || fail "копирование lib.sh"
    export PATH="$T/bin:$PATH"

    : >"$T/.world"
    return 0
}

# world_cleanup — убить процессы мира и удалить его (KEEP_WORLD=1 — оставить). Раннер
# вызывает её при выходе из теста.
world_cleanup() {
    [[ -n ${T-} && -d $T ]] || return 0
    local pg
    if [[ -f ${STUB_DIR-}/pids ]]; then
        while read -r pg; do
            if [[ -n $pg ]]; then kill -KILL -- "-$pg" 2>/dev/null || true; fi
        done <"$STUB_DIR/pids"
    fi
    _kill_stray_group_members
    if [[ ${KEEP_WORLD-} == 1 ]]; then
        printf 'мир сохранён: %s\n' "$T" >&2
    else
        chmod -R u+rwX "$T" 2>/dev/null
        rm -rf "$T"
    fi
    return 0
}

# Фоновые процессы теста (держатели flock, sleep…) — в группе процессов, которую создал
# timeout раннера; убиваем всех её членов, кроме себя и timeout.
_kill_stray_group_members() {
    local line rest my_pg pg pid st
    read -r line </proc/$$/stat || return 0
    rest=${line##*) }
    read -r _ _ my_pg _ <<<"$rest"
    [[ $my_pg == "$PPID" ]] || return 0
    for st in /proc/[0-9]*/stat; do
        pid=${st#/proc/}
        pid=${pid%/stat}
        if [[ $pid == "$$" || $pid == "$PPID" ]]; then continue; fi
        read -r line <"$st" 2>/dev/null || continue
        rest=${line##*) }
        read -r _ _ pg _ <<<"$rest"
        if [[ $pg == "$my_pg" ]]; then kill -KILL "$pid" 2>/dev/null || true; fi
    done
    return 0
}

# conf_set KEY VALUE — заменить/добавить ключ в $CARGOINTER_DEPLOY_CONF.
conf_set() {
    local f=$CARGOINTER_DEPLOY_CONF
    { grep -Ev "^$1=" "$f" || true; printf '%s=%s\n' "$1" "$2"; } >"$f.tmp" && mv "$f.tmp" "$f"
}

# stub_set NAME VALUE / stub_unset NAME — ключ стаба файлом (виден всем стабам мира).
stub_set() {
    printf '%s\n' "$2" >"$STUB_DIR/$1"
}

stub_unset() {
    rm -f "$STUB_DIR/$1"
}

# wait_until SECONDS CMD... — ждать, пока CMD не станет успешной (1 — не дождались).
wait_until() {
    local end=$((SECONDS + $1))
    shift
    until "$@"; do
        ((SECONDS < end)) || return 1
        sleep 0.1
    done
    return 0
}

# pid_alive PID — процесс существует и не зомби (убитый фоновый потомок теста остаётся
# зомби, пока его не дождались, и `kill -0` для него успешен). pid_dead PID — обратное.
pid_alive() {
    local s
    read -r s <"/proc/$1/stat" 2>/dev/null || return 1
    s=${s##*) }
    [[ ${s:0:1} != Z ]]
}

pid_dead() {
    ! pid_alive "$1"
}

# unit_state UNIT — состояние пользовательского юнита стаба systemd-run; unit_is UNIT STATE.
unit_state() {
    if [[ -f $STUB_DIR/units/$1 ]]; then cat "$STUB_DIR/units/$1"; else echo inactive; fi
}

unit_is() {
    [[ $(unit_state "$1") == "$2" ]]
}

# tg_count — число доставленных стабом curl сообщений Telegram; тексты — $STUB_DIR/tg/<n>.txt.
tg_count() {
    local n=0 f
    for f in "$STUB_DIR"/tg/*.txt; do
        if [[ -f $f ]]; then n=$((n + 1)); fi
    done
    printf '%s\n' "$n"
}

# state_value FILE KEY — значение key= из <BASE>/state/FILE.
state_value() {
    [[ -f $BASE/state/$1 ]] || return 0
    sed -n "s/^$2=//p" "$BASE/state/$1" | tail -n 1
}

# .gitignore базового коммита — единый список (спека «Раскладка»). Сверен с .gitignore
# репозитория в Задаче 15: Этап 0 не нашёл общих файлов сверх SHARED_LINKS (.env logs bot.log).
_fixture_gitignore() {
    cat <<'EOF'
.env
__pycache__/
*.py[cod]
db.sqlite3
/.venv
/logs
/bot.log
/REVISION
/static/
EOF
}

# _fake_refresh — после use_fake_executor: deploy/deploy.sh = fake-executor.sh, а
# deploy/fake-id = уникальная метка коммита (fake-executor пишет её в calls.log).
_fake_refresh() {
    [[ -f $T/.use_fake ]] || return 0
    mkdir -p "$T/work/deploy"
    cp "$TESTS_DIR/fake-executor.sh" "$T/work/deploy/deploy.sh" || fail "копирование fake-executor"
    printf 'fake-%s\n' "$(_counter fake)" >"$T/work/deploy/fake-id"
}

# _restore_after_unsupported — следующий коммит после commit_unsupported возвращает deploy.sh.
_restore_after_unsupported() {
    [[ -f $T/.saved_deploy_sh ]] || return 0
    [[ -e $T/work/deploy/deploy.sh ]] || cp "$T/.saved_deploy_sh" "$T/work/deploy/deploy.sh"
    rm -f "$T/.saved_deploy_sh"
}

# _commit_push MSG — коммит всего рабочего дерева $T/work и пуш в ту же ветку origin; печатает SHA.
_commit_push() {
    local w="$T/work" br
    _q git -C "$w" add -A
    _q git -C "$w" commit -q --allow-empty -m "$1"
    br=$(git -C "$w" symbolic-ref --short HEAD) || fail "commit: HEAD не на ветке"
    _q git -C "$w" push -q origin "HEAD:refs/heads/$br"
    git -C "$w" rev-parse HEAD
}

# commit_c0 → SHA поддерживаемого базового коммита (текущий deploy/ рабочего дерева репо,
# миграции myprofile, constraints.txt, requirements.txt, manage.py-заглушка, cargo/settings.py
# с APP_VERSION = '9.9.0', django.po, .gitignore).
commit_c0() {
    local w="$T/work"
    cp -R "$REPO_ROOT/deploy" "$w/" || fail "commit_c0: копирование deploy/"
    find "$w/deploy" -name __pycache__ -prune -exec rm -rf {} + || fail "commit_c0: __pycache__"
    find "$w/deploy" -name '*.pyc' -delete
    mkdir -p "$w/myprofile/migrations" "$w/cargo" "$w/locale/ru/LC_MESSAGES"
    : >"$w/myprofile/__init__.py"
    : >"$w/myprofile/migrations/__init__.py"
    cat >"$w/myprofile/migrations/0001_initial.py" <<'EOF'
# Заглушка миграции (bash-стенд выката).
from django.db import migrations


class Migration(migrations.Migration):
    initial = True
    dependencies = []
    operations = []
EOF
    printf 'django==5.2.7\n' >"$w/requirements.txt"
    printf 'Django==5.2.7\nasgiref==3.8.1\nsqlparse==0.5.3\n' >"$w/constraints.txt"
    cat >"$w/manage.py" <<'EOF'
#!/usr/bin/env python
# Заглушка manage.py (bash-стенд выката): вызовы обрабатывает стаб venv-python.
EOF
    : >"$w/cargo/__init__.py"
    cat >"$w/cargo/settings.py" <<'EOF'
# Заглушка настроек (bash-стенд выката).
APP_VERSION = '9.9.0'
EOF
    cat >"$w/locale/ru/LC_MESSAGES/django.po" <<'EOF'
msgid ""
msgstr ""
"Content-Type: text/plain; charset=UTF-8\n"

msgid "Выдача"
msgstr "Выдача"
EOF
    _fixture_gitignore >"$w/.gitignore"
    _fake_refresh
    _commit_push "c0: базовый коммит"
}

# commit MSG [путь=содержимое|путь=@del]... → SHA; пуш в текущую ветку $T/work (обычно main).
# Содержимое пишется с завершающим переводом строки.
commit() {
    local msg=$1 spec path content w="$T/work"
    shift
    for spec in "$@"; do
        [[ $spec == *=* ]] || fail "commit: ожидается путь=содержимое: $spec"
        path=${spec%%=*}
        content=${spec#*=}
        [[ -n $path ]] || fail "commit: пустой путь: $spec"
        if [[ $content == @del ]]; then
            rm -rf "${w:?}/$path"
        else
            mkdir -p "$(dirname "$w/$path")"
            printf '%s\n' "$content" >"$w/$path"
        fi
    done
    _restore_after_unsupported
    _fake_refresh
    _commit_push "$msg"
}

# commit_unsupported → SHA коммита в main без deploy/deploy.sh. Следующий commit сам
# возвращает deploy/deploy.sh (голова снова поддерживаемая).
commit_unsupported() {
    local w="$T/work"
    if [[ -f $w/deploy/deploy.sh ]]; then
        cp "$w/deploy/deploy.sh" "$T/.saved_deploy_sh"
        rm -f "$w/deploy/deploy.sh"
    fi
    _commit_push "unsupported: без deploy/deploy.sh"
}

# commit_side BRANCH MSG [путь=…]... → SHA коммита только в ветке BRANCH origin (не в main);
# $T/work возвращается на main.
commit_side() {
    local br=$1 sha
    shift
    if git -C "$T/work" rev-parse -q --verify "refs/heads/$br" >/dev/null; then
        _q git -C "$T/work" checkout -q "$br"
    else
        _q git -C "$T/work" checkout -q -b "$br"
    fi
    sha=$(commit "$@")
    _q git -C "$T/work" checkout -q main
    printf '%s\n' "$sha"
}

# merge_branch MSG FUNC [ARGS...] → SHA merge-коммита (--no-ff) в main. FUNC делает коммиты
# ветки (через commit); они в origin/main, но не first-parent. Вывод FUNC —
# $T/branch-<n>.out, SHA головы ветки — branch_tip.
merge_branch() {
    local msg=$1 n br
    shift
    (($#)) || fail "merge_branch: нужна функция ветки"
    n=$(_counter branch)
    br="branch-$n"
    _q git -C "$T/work" checkout -q -b "$br"
    "$@" >"$T/branch-$n.out" || fail "merge_branch: функция ветки $1 вернула ошибку"
    git -C "$T/work" rev-parse HEAD >"$T/branch_tip"
    _q git -C "$T/work" checkout -q main
    _q git -C "$T/work" merge -q --no-ff -m "$msg" "$br"
    _q git -C "$T/work" push -q origin HEAD:refs/heads/main
    git -C "$T/work" rev-parse HEAD
}

# branch_tip — SHA головы ветки последнего merge_branch.
branch_tip() {
    cat "$T/branch_tip"
}

# use_fake_executor — в следующих коммитах (включая commit_c0, если он ещё не сделан)
# deploy/deploy.sh = fake-executor.sh.
use_fake_executor() {
    : >"$T/.use_fake"
}

# fake_id_of SHA — метка fake-executor в коммите SHA (fake-executor пишет «id=<метка>»).
fake_id_of() {
    git -C "$T/work" show "$1:deploy/fake-id"
}

# _mark_applied REL — миграции релиза считаются применёнными (как на проде при переходе).
_mark_applied() {
    local f app name line
    touch "$STUB_DIR/applied"
    for f in "$1"/*/migrations/0*.py; do
        [[ -f $f ]] || continue
        app=${f%/migrations/*}
        app=${app##*/}
        name=${f##*/}
        line="$app.${name%.py}"
        grep -qxF "$line" "$STUB_DIR/applied" || printf '%s\n' "$line" >>"$STUB_DIR/applied"
    done
    return 0
}

# install_current SHA — как переход: `cargointer-deploy --bootstrap SHA`, затем ссылки
# current и STATIC_LINK; миграции релиза — в $STUB_DIR/applied. Вызовы стабов при этом
# переносятся из calls.log в calls.setup.log (calls.log — только то, что после фикстуры).
install_current() {
    local sha=$1 rc
    local_deploy --bootstrap "$sha"
    rc=$?
    ((rc == 0)) || fail "install_current: --bootstrap $sha → код $rc; out: $(_short "$T/out"); err: $(_short "$T/err")"
    [[ -d $BASE/releases/$sha ]] || fail "install_current: нет $BASE/releases/$sha после --bootstrap"
    if ! { ln -sfn "releases/$sha" "$BASE/current.tmp" && mv -T "$BASE/current.tmp" "$BASE/current"; }; then
        fail "install_current: ссылка current"
    fi
    if ! { ln -sfn "$BASE/releases/$sha/static" "$STATIC_LINK.tmp" && mv -T "$STATIC_LINK.tmp" "$STATIC_LINK"; }; then
        fail "install_current: ссылка static"
    fi
    _mark_applied "$BASE/releases/$sha"
    cat "$STUB_DIR/calls.log" >>"$STUB_DIR/calls.setup.log"
    : >"$STUB_DIR/calls.log"
    return 0
}

# fake_current SHA — current без --bootstrap (до Задачи 10; потом тесты, где нужен полноценный
# current, переходят на install_current): git worktree релиза из repo.git, REVISION, ссылки
# .env/logs/bot.log на shared/, пустой static/, ссылки current и STATIC_LINK; SHA дописывается в
# state/deployed (как после --bootstrap); миграции релиза — в $STUB_DIR/applied (как у
# install_current: на проде миграции current применены). Без venv и без вызовов стабов.
fake_current() {
    local sha=$1 rel="$BASE/releases/$1" name
    _q git -C "$BASE/repo.git" fetch -q origin '+refs/heads/main:refs/remotes/origin/main'
    _q git -C "$BASE/repo.git" worktree add -q --detach "$rel" "$sha"
    printf '%s\n' "$sha" >"$rel/REVISION" || fail "fake_current: REVISION"
    for name in .env logs bot.log; do
        ln -sfn "../../shared/$name" "$rel/$name" || fail "fake_current: ссылка $name"
    done
    mkdir -p "$rel/static" || fail "fake_current: static"
    if ! { ln -sfn "releases/$sha" "$BASE/current.tmp" && mv -T "$BASE/current.tmp" "$BASE/current"; }; then
        fail "fake_current: ссылка current"
    fi
    if ! { ln -sfn "$rel/static" "$STATIC_LINK.tmp" && mv -T "$STATIC_LINK.tmp" "$STATIC_LINK"; }; then
        fail "fake_current: ссылка static"
    fi
    if ! grep -qxF "$sha" "$BASE/state/deployed" 2>/dev/null; then
        printf '%s\n' "$sha" >>"$BASE/state/deployed"
    fi
    _mark_applied "$rel"
    return 0
}

# _run_wrapper ARGS... — обёртка из конфига через bash; stdout → $DEPLOY_OUT ($T/out),
# stderr → $DEPLOY_ERR ($T/err); код — возвращается и пишется в $T/code.
_run_wrapper() {
    local out=${DEPLOY_OUT:-$T/out} err=${DEPLOY_ERR:-$T/err} rc=0
    bash "$(conf_value WRAPPER)" "$@" </dev/null >"$out" 2>"$err" || rc=$?
    printf '%s\n' "$rc" >"$T/code"
    return "$rc"
}

# ssh_deploy WORDS... — обёртка как forced command: SSH_ORIGINAL_COMMAND="WORDS" (обычно
# «SHA MODE»; можно передать мусор), SSH_CONNECTION задан; возвращает код выхода.
ssh_deploy() {
    SSH_CONNECTION='1.2.3.4 1 5.6.7.8 22' SSH_ORIGINAL_COMMAND="$*" _run_wrapper
}

# local_deploy ARGS... — локальный запуск обёртки (без SSH_*): «SHA MODE», --bootstrap SHA, …
local_deploy() {
    unset SSH_CONNECTION SSH_ORIGINAL_COMMAND
    _run_wrapper "$@"
}
