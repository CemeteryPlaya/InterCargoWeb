#!/usr/bin/env bash
# Тесты режима finish (Задача 18, спека «Исполнитель», шаги 0 и 5, «Провал», «Релиз с
# остановкой»): второй шаг ручного релиза. Без остановки (stop=0) — переключение, проверка жизни
# и автооткат на prepared.previous, как в auto. С остановкой (stop=1) — state/maintenance,
# остановка qcluster → cargointer → cargointer-bot, бэкап, migrate, переключение, удаление
# maintenance, запуск, проверка жизни; провал до переключения — по числу применённых миграций
# (ничего — запуск на старом коде, 3; частично — 4, сервисы остановлены); после переключения —
# 4 без отката. Успех — SHA в state/deployed (stop=1 — и в state/barriers), prepared удалён,
# напоминание про задержанные пуши, 0 finished.
# Раннер: bash deploy/tests/test_deploy.sh finish_

# --------------------------------------------------------------------------------------
# Помощники (префикс _tf_)
# --------------------------------------------------------------------------------------

_tf_log() {
    printf '%s\n' "$BASE/shared/logs/deploy.log"
}

# _tf_expect CODE WORD [ОПИСАНИЕ] — код и итоговая строка последнего запуска обёртки.
_tf_expect() {
    local rc
    rc=$(cat "$T/code")
    [[ $rc == "$1" ]] ||
        fail "код выхода $rc, ожидался $1${3:+ ($3)}; out: $(_short "$T/out"); журнал: $(tail -n 12 "$(_tf_log)" | tr '\n' '|')"
    assert_eq "result=$1 $2" "$(tail -n 1 "$T/out")" "итог${3:+ ($3)}"
    assert_only_status_lines "$T/out"
    assert_eq '' "$(cat "$T/err")" "stderr${3:+ ($3)}"
}

# _tf_tg_all — все сообщения Telegram теста одним файлом; печатает путь.
_tf_tg_all() {
    local f
    : >"$T/tg-all"
    for f in "$STUB_DIR"/tg/*.txt; do
        if [[ -f $f ]]; then cat "$f" >>"$T/tg-all"; fi
    done
    printf '%s\n' "$T/tg-all"
}

# _tf_tg_last — путь последнего сообщения Telegram.
_tf_tg_last() {
    printf '%s\n' "$STUB_DIR/tg/$(tg_count).txt"
}

# _tf_clean_exit — после итога: inprogress удалён, run/ пуст, блокировка свободна.
_tf_clean_exit() {
    local left
    assert_no_file "$BASE/state/inprogress"
    left=$(find "$BASE/state/run" -mindepth 1 -maxdepth 1 2>/dev/null | head -n 1)
    assert_eq '' "$left" "state/run/<runid> удалён"
    flock -n "$BASE/state/lock" true || fail "блокировка state/lock не освобождена"
}

# _tf_line ERE — номер первой строки calls.log по ERE (нет — пусто).
_tf_line() {
    grep -En -m 1 -- "$1" "$STUB_DIR/calls.log" | cut -d: -f1
}

# _tf_order ERE... — первые строки calls.log по каждому ERE есть и идут в этом порядке.
_tf_order() {
    local prev=0 prev_re='' re n
    for re in "$@"; do
        n=$(_tf_line "$re")
        [[ -n $n ]] || fail "порядок: нет вызова по /$re/; calls.log: $(_short "$STUB_DIR/calls.log")"
        ((n > prev)) || fail "порядок: /$re/ (строка $n) не позже /$prev_re/ (строка $prev)"
        prev=$n prev_re=$re
    done
    return 0
}

# _tf_applies — число вызовов migrate --noinput (применение миграций).
_tf_applies() {
    calls_count 'manage\.py migrate --noinput$'
}

# _tf_sys UNIT — состояние системного юнита в стабах (нет файла — active, как у стаба systemctl).
_tf_sys() {
    if [[ -f $STUB_DIR/sys/$1 ]]; then cat "$STUB_DIR/sys/$1"; else echo active; fi
}

# _tf_no_sudo — ни одной команды sudo (ни остановки, ни перезапуска).
_tf_no_sudo() {
    assert_eq 0 "$(calls_count '^sudo ')" "sudo"
}

# _tf_c0 — C0 в main и current = C0 (переход через --bootstrap; миграции C0 применены).
_tf_c0() {
    C0=$(commit_c0)
    install_current "$C0"
}

# _tf_prepare SHA STOP — prepare SHA → 6 prepared с stop=STOP; затем calls.log и sudo.log
# очищаются (в них — только finish), TG0 — число сообщений Telegram до finish.
_tf_prepare() {
    ssh_deploy "$1 prepare"
    _tf_expect 6 prepared "prepare ${1:0:7}"
    assert_eq "$2" "$(state_value prepared stop)" "prepared.stop"
    : >"$STUB_DIR/calls.log"
    : >"$STUB_DIR/sudo.log"
    TG0=$(tg_count)
}

# _tf_tg_new — число сообщений Telegram после _tf_prepare.
_tf_tg_new() {
    printf '%s\n' "$(($(tg_count) - TG0))"
}

# _tf_destructive — коммит релиза с остановкой: расширяющая 0002_add и разрушающая 0003_rm с
# отметкой destructive-ok; печатает SHA.
_tf_destructive() {
    local appr
    appr="$(cat "$T/work/deploy/migration_approvals.txt")"$'\n'"myprofile.0003_rm destructive-ok удаление колонки"
    commit "d1: удаление колонки" "$_TF_MIG" "$_TF_DESTR" "deploy/migration_approvals.txt=$appr"
}

readonly _TF_MIG='myprofile/migrations/0002_add.py=# добавление поля'
readonly _TF_DESTR='myprofile/migrations/0003_rm.py=# STUB-DESTRUCTIVE удаление колонки'

readonly _TF_REMINDER='пуши, задержанные во время ручного релиза, сами не выкатятся — Run workflow mode=auto \(голова main\)'

readonly _TF_OK_NOSTOP=$'step=fetch ok\nstep=switch ok\nstep=restart ok\nstep=schedules ok\nstep=health ok\nstep=cleanup ok\nresult=0 finished'
readonly _TF_OK_STOP=$'step=fetch ok\nstep=stop-services ok\nstep=backup ok\nstep=migrate ok\nstep=switch ok\nstep=restart ok\nstep=schedules ok\nstep=health ok\nstep=cleanup ok\nresult=0 finished'

readonly _TF_SUDO_STOP='sudo -n /usr/bin/systemctl stop cargointer-qcluster
sudo -n /usr/bin/systemctl stop cargointer
sudo -n /usr/bin/systemctl stop cargointer-bot'
readonly _TF_SUDO_START='sudo -n /usr/bin/systemctl restart cargointer
sudo -n /usr/bin/systemctl restart cargointer-bot
sudo -n /usr/bin/systemctl restart --no-block cargointer-qcluster'

# --------------------------------------------------------------------------------------
# Без остановки (stop=0)
# --------------------------------------------------------------------------------------

t_finish_no_stop_switches() {
    local m1
    _tf_c0
    # Расширяющая миграция: её применил prepare; finish только переключает.
    m1=$(commit "m1: миграция" "$_TF_MIG")
    _tf_prepare "$m1" 0
    assert_grep "$STUB_DIR/applied" '^myprofile\.0002_add$'
    ssh_deploy "$m1 finish"
    _tf_expect 0 finished
    assert_eq "$_TF_OK_NOSTOP" "$(cat "$T/out")" "строки статуса"
    assert_link_to "$BASE/current" "$m1"
    assert_link_to "$STATIC_LINK" "$m1"
    assert_eq "$C0"$'\n'"$m1" "$(cat "$BASE/state/deployed")" "state/deployed"
    assert_no_grep "$BASE/state/barriers" "^$m1\$"
    assert_no_file "$BASE/state/prepared"
    assert_no_file "$BASE/state/prepared.plan"
    assert_no_file "$BASE/state/maintenance"
    # Без остановки: ни остановок, ни бэкапа, ни migrate — только перезапуск как в auto.
    assert_eq "$_TF_SUDO_START" "$(grep '^sudo ' "$STUB_DIR/calls.log")" "команды sudo"
    assert_eq 0 "$(calls_count '^pg_dump ')" "pg_dump"
    assert_eq 0 "$(_tf_applies)" "migrate --noinput"
    assert_eq 0 "$(calls_count '^df ')" "сборки нет"
    assert_eq 1 "$(calls_count 'setup_background_schedules')" "расписания"
    assert_grep "$(_tf_log)" "проверка жизни ${m1:0:7}: пройдена"
    assert_eq 1 "$(calls_count 'cargointer-qcheck-')" "таймер проверки qcluster"
    assert_eq 1 "$(_tf_tg_new)" "одно сообщение"
    assert_grep "$(_tf_tg_last)" '^✅ '
    _tf_clean_exit
    return 0
}

t_finish_failure_rolls_back_to_prepared_previous() {
    local s1
    _tf_c0
    s1=$(commit "s1: сломанный релиз" docs/1.txt=1)
    _tf_prepare "$s1" 0
    # /healthz/ нового релиза отдаёт прежнюю revision → автооткат на prepared.previous.
    STUB_HEALTH_STALE=$s1 ssh_deploy "$s1 finish"
    _tf_expect 3 rolled-back
    assert_eq $'step=fetch ok\nstep=switch ok\nstep=restart ok\nstep=schedules ok\nstep=health fail\nstep=rollback ok\nresult=3 rolled-back' \
        "$(cat "$T/out")" "строки статуса"
    assert_link_to "$BASE/current" "$C0"
    assert_link_to "$STATIC_LINK" "$C0"
    assert_eq "$(state_value prepared previous)" "$C0" "prepared.previous"
    assert_grep "$(_tf_log)" "проверка жизни ${C0:0:7}: пройдена"
    assert_eq "$C0" "$(cat "$BASE/state/deployed")" "s1 не в state/deployed"
    assert_no_grep "$BASE/state/barriers" "^$s1\$"
    # Подготовленный релиз остаётся: можно повторить finish или abort.
    assert_eq "$s1" "$(state_value prepared sha)" "state/prepared остался"
    assert_file "$BASE/releases/$s1/REVISION"
    assert_grep "$(_tf_tg_last)" '^⚠️ откатился'
    _tf_clean_exit
    return 0
}

# --------------------------------------------------------------------------------------
# Отказы (до шагов 1–3)
# --------------------------------------------------------------------------------------

t_finish_without_prepare_refused() {
    local s1
    _tf_c0
    s1=$(commit "s1: обычный" docs/1.txt=1)
    : >"$STUB_DIR/calls.log"
    ssh_deploy "$s1 finish"
    _tf_expect 2 refused "finish без prepare"
    assert_no_file "$BASE/state/prepared"
    assert_no_file "$BASE/releases/$s1"
    assert_link_to "$BASE/current" "$C0"
    _tf_no_sudo
    assert_eq 0 "$(calls_count '^(df|pg_dump|psql) ')" "ни сборки, ни БД"
    _tf_clean_exit
    return 0
}

t_finish_foreign_sha_refused() {
    local s1 s2 saved
    _tf_c0
    s1=$(commit "s1: подготовлен" docs/1.txt=1)
    _tf_prepare "$s1" 0
    saved=$(cat "$BASE/state/prepared")
    s2=$(commit "s2: чужой" docs/2.txt=2)
    ssh_deploy "$s2 finish"
    _tf_expect 2 refused "finish чужого SHA"
    assert_eq $'step=fetch fail\nresult=2 refused' "$(cat "$T/out")" "отказ до шагов 1–3"
    assert_grep "$(_tf_log)" "подготовлен ${s1:0:7}"
    assert_eq "$saved" "$(cat "$BASE/state/prepared")" "state/prepared не тронут"
    assert_file "$BASE/state/prepared.plan"
    assert_file "$BASE/releases/$s1/REVISION"
    assert_no_file "$BASE/releases/$s2"
    assert_link_to "$BASE/current" "$C0"
    _tf_no_sudo
    assert_eq 0 "$(calls_count '^(df|pg_dump|psql) ')" "ни сборки, ни БД"
    _tf_clean_exit
    return 0
}

t_finish_after_current_changed_refused() {
    local s1 saved
    _tf_c0
    s1=$(commit "s1: подготовлен" docs/1.txt=1)
    _tf_prepare "$s1" 0
    saved=$(cat "$BASE/state/prepared")
    # После prepare current сменился (ручное переключение): prepared.previous ≠ current.
    if ! { ln -sfn "releases/$s1" "$BASE/current.tmp" && mv -T "$BASE/current.tmp" "$BASE/current"; }; then
        fail "перестановка current"
    fi
    ssh_deploy "$s1 finish"
    _tf_expect 2 refused "current сменился"
    assert_eq $'step=fetch fail\nresult=2 refused' "$(cat "$T/out")" "отказ до шагов 1–3"
    assert_grep "$(_tf_log)" 'после prepare текущий релиз сменился — abort и prepare заново'
    assert_grep "$(_tf_tg_all)" 'после prepare текущий релиз сменился — abort и prepare заново'
    assert_eq "$saved" "$(cat "$BASE/state/prepared")" "state/prepared не тронут"
    assert_link_to "$BASE/current" "$s1"
    _tf_no_sudo
    _tf_clean_exit
    return 0
}

# --------------------------------------------------------------------------------------
# С остановкой (stop=1): успех
# --------------------------------------------------------------------------------------

t_finish_stop_order_and_steps() {
    local d1
    _tf_c0
    d1=$(_tf_destructive)
    _tf_prepare "$d1" 1
    ssh_deploy "$d1 finish"
    _tf_expect 0 finished "релиз с остановкой"
    assert_eq "$_TF_OK_STOP" "$(cat "$T/out")" "строки статуса"
    # Остановка qcluster → cargointer → cargointer-bot, бэкап, migrate, переключение, запуск.
    _tf_order '^sudo -n /usr/bin/systemctl stop cargointer-qcluster$' \
        '^sudo -n /usr/bin/systemctl stop cargointer$' \
        '^sudo -n /usr/bin/systemctl stop cargointer-bot$' \
        '^pg_dump ' \
        'manage\.py migrate --noinput$' \
        '^systemctl show -p NRestarts' \
        '^sudo -n /usr/bin/systemctl restart cargointer$' \
        'setup_background_schedules' \
        '^curl .*healthz'
    assert_eq "$_TF_SUDO_STOP"$'\n'"$_TF_SUDO_START" "$(grep '^sudo ' "$STUB_DIR/calls.log")" "команды sudo"
    assert_no_grep "$STUB_DIR/calls.log" 'DENIED'
    assert_eq 1 "$(_tf_applies)" "migrate --noinput"
    assert_grep "$STUB_DIR/calls.log" 'PGOPTIONS=-c lock_timeout=10s .*manage\.py migrate --noinput$'
    assert_grep "$STUB_DIR/applied" '^myprofile\.0002_add$'
    assert_grep "$STUB_DIR/applied" '^myprofile\.0003_rm$'
    assert_link_to "$BASE/current" "$d1"
    assert_link_to "$STATIC_LINK" "$d1"
    assert_eq active "$(_tf_sys cargointer)" "cargointer"
    assert_eq active "$(_tf_sys cargointer-bot)" "cargointer-bot"
    assert_eq "$C0"$'\n'"$d1" "$(cat "$BASE/state/deployed")" "state/deployed"
    assert_eq "$d1" "$(cat "$BASE/state/barriers")" "state/barriers"
    assert_eq 1 "$(grep -cFx -- "$d1" "$BASE/state/barriers")" "SHA в state/barriers ровно один раз"
    assert_no_file "$BASE/state/prepared"
    assert_no_file "$BASE/state/prepared.plan"
    assert_grep "$(_tf_log)" "проверка жизни ${d1:0:7}: пройдена"
    assert_grep "$(_tf_tg_last)" '^✅ '
    _tf_clean_exit
    return 0
}

t_finish_stop_maintenance_lifecycle() {
    local d1
    _tf_c0
    d1=$(_tf_destructive)
    _tf_prepare "$d1" 1
    assert_no_file "$BASE/state/maintenance"
    ssh_deploy "$d1 finish"
    _tf_expect 0 finished
    # Стаб sudo пишет, был ли state/maintenance в момент каждой команды: при остановке — был
    # (ExecStartPre не даст юнитам подняться), при запуске — уже снят.
    assert_eq "$(printf 'maintenance=yes -n /usr/bin/systemctl stop %s\n' cargointer-qcluster cargointer cargointer-bot)
maintenance=no -n /usr/bin/systemctl restart cargointer
maintenance=no -n /usr/bin/systemctl restart cargointer-bot
maintenance=no -n /usr/bin/systemctl restart --no-block cargointer-qcluster" "$(cat "$STUB_DIR/sudo.log")" "sudo.log"
    assert_no_file "$BASE/state/maintenance"
    assert_no_file "$BASE/state/maintenance.tmp"
    _tf_clean_exit
    return 0
}

# --------------------------------------------------------------------------------------
# С остановкой: провал до переключения
# --------------------------------------------------------------------------------------

# _tf_restarted_old D1 — после провала «ничего не применено»: maintenance снят, сервисы запущены
# на старом коде (current = C0, проверка жизни C0), prepared и релиз D1 остаются.
_tf_restarted_old() {
    local d1=$1
    assert_no_file "$BASE/state/maintenance"
    assert_eq active "$(_tf_sys cargointer)" "cargointer"
    assert_eq active "$(_tf_sys cargointer-bot)" "cargointer-bot"
    assert_eq active "$(_tf_sys cargointer-qcluster)" "cargointer-qcluster"
    assert_eq "$_TF_SUDO_STOP"$'\n'"$_TF_SUDO_START" "$(grep '^sudo ' "$STUB_DIR/calls.log")" "команды sudo"
    assert_grep "$(_tf_log)" "проверка жизни ${C0:0:7}: пройдена"
    assert_link_to "$BASE/current" "$C0"
    assert_link_to "$STATIC_LINK" "$C0"
    assert_eq "$d1" "$(state_value prepared sha)" "state/prepared остался"
    assert_file "$BASE/state/prepared.plan"
    assert_file "$BASE/releases/$d1/REVISION"
    assert_eq "$C0" "$(cat "$BASE/state/deployed")" "state/deployed"
    assert_no_file "$BASE/state/barriers"
    assert_grep "$(_tf_tg_all)" 'не выкачено, сервисы перезапущены на старом коде'
}

t_finish_stop_backup_fail_restarts_old() {
    local d1 before
    _tf_c0
    d1=$(_tf_destructive)
    _tf_prepare "$d1" 1
    before=$(cat "$STUB_DIR/applied")
    STUB_PGDUMP_FAIL=1 ssh_deploy "$d1 finish"
    _tf_expect 3 not-deployed "pg_dump упал"
    assert_eq $'step=fetch ok\nstep=stop-services ok\nstep=backup fail\nstep=rollback ok\nresult=3 not-deployed' \
        "$(cat "$T/out")" "строки статуса"
    assert_eq 0 "$(_tf_applies)" "migrate --noinput"
    assert_eq "$before" "$(cat "$STUB_DIR/applied")" "applied не изменился"
    _tf_restarted_old "$d1"
    _tf_clean_exit
    return 0
}

t_finish_stop_migrate_fail_before_apply_restarts_old() {
    local d1 before
    _tf_c0
    d1=$(_tf_destructive)
    _tf_prepare "$d1" 1
    before=$(cat "$STUB_DIR/applied")
    STUB_MIGRATE_FAIL=1 ssh_deploy "$d1 finish"
    _tf_expect 3 not-deployed "migrate упал до применения"
    assert_eq $'step=fetch ok\nstep=stop-services ok\nstep=backup ok\nstep=migrate fail\nstep=rollback ok\nresult=3 not-deployed' \
        "$(cat "$T/out")" "строки статуса"
    assert_eq 1 "$(_tf_applies)" "migrate --noinput"
    assert_eq "$before" "$(cat "$STUB_DIR/applied")" "applied не изменился"
    # Решение — по migrate --plan подготовленного релиза после провала.
    assert_eq 1 "$(calls_count 'manage\.py migrate --plan$')" "migrate --plan"
    _tf_restarted_old "$d1"
    _tf_clean_exit
    return 0
}

t_finish_stop_partial_apply_exit4_stays_stopped() {
    local d1
    _tf_c0
    d1=$(_tf_destructive)
    _tf_prepare "$d1" 1
    STUB_MIGRATE_FAIL_AFTER=1 ssh_deploy "$d1 finish"
    _tf_expect 4 critical "частично применено"
    assert_eq $'step=fetch ok\nstep=stop-services ok\nstep=backup ok\nstep=migrate fail\nresult=4 critical' \
        "$(cat "$T/out")" "строки статуса"
    assert_grep "$STUB_DIR/applied" '^myprofile\.0002_add$'
    assert_no_grep "$STUB_DIR/applied" '^myprofile\.0003_rm$'
    # Сервисы остановлены и не запускаются; maintenance и prepared остаются.
    assert_eq "$_TF_SUDO_STOP" "$(grep '^sudo ' "$STUB_DIR/calls.log")" "только остановка"
    assert_eq inactive "$(_tf_sys cargointer)" "cargointer"
    assert_eq inactive "$(_tf_sys cargointer-bot)" "cargointer-bot"
    assert_eq inactive "$(_tf_sys cargointer-qcluster)" "cargointer-qcluster"
    assert_file "$BASE/state/maintenance"
    assert_eq "$d1" "$(state_value maintenance sha)" "maintenance.sha"
    assert_eq "$d1" "$(state_value prepared sha)" "state/prepared остался"
    assert_file "$BASE/releases/$d1/REVISION"
    assert_link_to "$BASE/current" "$C0"
    assert_eq 0 "$(calls_count '^curl .*healthz')" "проверки жизни нет"
    assert_eq "$C0" "$(cat "$BASE/state/deployed")" "state/deployed"
    assert_no_file "$BASE/state/barriers"
    assert_grep "$(_tf_tg_last)" '^🛑 КРИТИЧНО: схема частично изменена, сервисы остановлены'
    _tf_clean_exit
    return 0
}

# --------------------------------------------------------------------------------------
# С остановкой: провал после переключения — без отката
# --------------------------------------------------------------------------------------

t_finish_stop_health_fail_no_rollback_exit4() {
    local d1
    _tf_c0
    d1=$(_tf_destructive)
    _tf_prepare "$d1" 1
    STUB_HEALTH_DOWN=$d1 ssh_deploy "$d1 finish"
    _tf_expect 4 critical "проверка жизни после переключения"
    assert_eq $'step=fetch ok\nstep=stop-services ok\nstep=backup ok\nstep=migrate ok\nstep=switch ok\nstep=restart ok\nstep=schedules ok\nstep=health fail\nresult=4 critical' \
        "$(cat "$T/out")" "строки статуса (без rollback)"
    assert_link_to "$BASE/current" "$d1"
    assert_link_to "$STATIC_LINK" "$d1"
    # Ровно одно переключение и один запуск — без отката.
    assert_eq 1 "$(grep -Ec '^[0-9-]+ [0-9:]+ deploy\[[0-9a-f-]+\]: переключение ссылок на ' "$(_tf_log)")" \
        "переключений ссылок"
    assert_eq 1 "$(calls_count '^sudo -n /usr/bin/systemctl restart cargointer$')" "запусков cargointer"
    assert_no_file "$BASE/state/maintenance"
    assert_eq "$C0" "$(cat "$BASE/state/deployed")" "d1 не в state/deployed"
    # migrate прошёл — схема изменена: барьер записан сразу после него.
    assert_eq "$d1" "$(cat "$BASE/state/barriers")" "state/barriers"
    assert_eq 0 "$(calls_count 'cargointer-qcheck-')" "таймера проверки qcluster нет"
    assert_grep "$(_tf_tg_last)" '^🛑 КРИТИЧНО'
    assert_grep "$(_tf_tg_last)" 'SETUP\.txt'
    _tf_clean_exit
    return 0
}

# --------------------------------------------------------------------------------------
# Барьер и напоминание
# --------------------------------------------------------------------------------------

t_finish_third_party_barrier_and_rollback_refused() {
    local m1
    _tf_c0
    printf 'django_q.0099_x\n' >"$STUB_DIR/thirdparty"
    m1=$(commit "m1: обновлён пакет" docs/1.txt=1)
    _tf_prepare "$m1" 1
    assert_no_grep "$STUB_DIR/applied" '^django_q\.0099_x$'
    ssh_deploy "$m1 finish"
    _tf_expect 0 finished "сторонняя миграция"
    assert_eq "$_TF_OK_STOP" "$(cat "$T/out")" "строки статуса"
    assert_grep "$STUB_DIR/applied" '^django_q\.0099_x$'
    assert_eq "$m1" "$(cat "$BASE/state/barriers")" "state/barriers"
    assert_link_to "$BASE/current" "$m1"
    _tf_clean_exit
    # Откат на релиз раньше барьера — отказ.
    : >"$STUB_DIR/calls.log"
    ssh_deploy "$C0 rollback"
    _tf_expect 2 refused "rollback через барьер"
    assert_grep "$(_tf_log)" "откат через релиз с остановкой невозможен \(схема или пакеты несовместимы\), восстановление из дампа вручную \(барьер ${m1:0:7}\)"
    assert_link_to "$BASE/current" "$m1"
    _tf_no_sudo
    _tf_clean_exit
    return 0
}

# Релиз с остановкой только из-за сторонних миграций: после успешного migrate проверка жизни
# падает (4 critical, current = новый). Барьер уже записан — rollback на старый релиз отклоняется
# (иначе старый код работал бы на новой схеме пакетов).
t_finish_stop_fail_after_migrate_records_barrier() {
    local m1
    _tf_c0
    printf 'django_q.0099_x\n' >"$STUB_DIR/thirdparty"
    m1=$(commit "m1: обновлён пакет" docs/1.txt=1)
    _tf_prepare "$m1" 1
    STUB_HEALTH_DOWN=1 ssh_deploy "$m1 finish"
    _tf_expect 4 critical "проверка жизни после migrate"
    assert_grep "$STUB_DIR/applied" '^django_q\.0099_x$'
    assert_link_to "$BASE/current" "$m1"
    assert_eq "$m1" "$(cat "$BASE/state/barriers")" "state/barriers"
    assert_eq "$C0" "$(cat "$BASE/state/deployed")" "m1 не в state/deployed"
    _tf_clean_exit
    : >"$STUB_DIR/calls.log"
    ssh_deploy "$C0 rollback"
    _tf_expect 2 refused "rollback через барьер после провала finish"
    assert_grep "$(_tf_log)" "откат через релиз с остановкой невозможен \(схема или пакеты несовместимы\), восстановление из дампа вручную \(барьер ${m1:0:7}\)"
    assert_link_to "$BASE/current" "$m1"
    _tf_no_sudo
    _tf_clean_exit
    return 0
}

# Релиз с остановкой, а state/barriers записать нельзя (ни после migrate, ни при успехе):
# state/prepared остаётся — иначе abort не отличил бы этот релиз от stop=0 (без prepared stop
# выводится из state/barriers) — и сообщение просит дописать SHA вручную.
t_finish_stop_barrier_write_fail_keeps_prepared() {
    local d1
    _tf_c0
    d1=$(_tf_destructive)
    _tf_prepare "$d1" 1
    # Каталог на месте файла: дописывание в state/barriers не удаётся (в том числе под root).
    mkdir "$BASE/state/barriers" || fail "mkdir state/barriers"
    ssh_deploy "$d1 finish"
    _tf_expect 0 finished "выкачен, барьер не записан"
    assert_link_to "$BASE/current" "$d1"
    assert_eq "$C0"$'\n'"$d1" "$(cat "$BASE/state/deployed")" "state/deployed"
    assert_eq "$d1" "$(state_value prepared sha)" "state/prepared оставлен"
    assert_file "$BASE/state/prepared.plan"
    assert_grep "$(_tf_tg_last)" 'SHA не записан в state/barriers — допишите его вручную'
    assert_grep "$(_tf_tg_last)" 'state/prepared оставлен'
    _tf_clean_exit
    return 0
}

t_finish_reminder_text() {
    local s1 d1
    _tf_c0
    s1=$(commit "s1: обычный" docs/1.txt=1)
    _tf_prepare "$s1" 0
    ssh_deploy "$s1 finish"
    _tf_expect 0 finished "stop=0"
    assert_eq 1 "$(_tf_tg_new)" "одно сообщение"
    assert_grep "$(_tf_tg_last)" '^✅ '
    assert_grep "$(_tf_tg_last)" "${s1:0:7}"
    assert_grep "$(_tf_tg_last)" "$_TF_REMINDER"
    # С остановкой — то же напоминание.
    d1=$(_tf_destructive)
    _tf_prepare "$d1" 1
    ssh_deploy "$d1 finish"
    _tf_expect 0 finished "stop=1"
    assert_grep "$(_tf_tg_last)" '^✅ '
    assert_grep "$(_tf_tg_last)" "$_TF_REMINDER"
    _tf_clean_exit
    return 0
}
