#!/usr/bin/env bash
# Тесты режима prepare (Задача 17, спека «Исполнитель», шаги 0 и 5, «Релиз с остановкой»):
# первый шаг ручного релиза — сборка, проверка миграций, план, бэкап (всегда) и миграции (только
# не в релизе с остановкой); current не меняется, ничего не перезапускается, state/prepared и
# state/prepared.plan записаны, выход 6 prepared. Пока есть prepared, auto задержан (5), второй
# prepare — отказ (2).
# Раннер: bash deploy/tests/test_deploy.sh prepare_

# --------------------------------------------------------------------------------------
# Помощники (префикс _tp_)
# --------------------------------------------------------------------------------------

_tp_log() {
    printf '%s\n' "$BASE/shared/logs/deploy.log"
}

# _tp_expect CODE WORD [ОПИСАНИЕ] — код и итоговая строка последнего запуска обёртки.
_tp_expect() {
    local rc
    rc=$(cat "$T/code")
    [[ $rc == "$1" ]] ||
        fail "код выхода $rc, ожидался $1${3:+ ($3)}; out: $(_short "$T/out"); журнал: $(tail -n 8 "$(_tp_log)" | tr '\n' '|')"
    assert_eq "result=$1 $2" "$(tail -n 1 "$T/out")" "итог${3:+ ($3)}"
    assert_only_status_lines "$T/out"
    assert_eq '' "$(cat "$T/err")" "stderr${3:+ ($3)}"
}

# _tp_tg_all — все сообщения Telegram теста одним файлом; печатает путь.
_tp_tg_all() {
    local f
    : >"$T/tg-all"
    for f in "$STUB_DIR"/tg/*.txt; do
        if [[ -f $f ]]; then cat "$f" >>"$T/tg-all"; fi
    done
    printf '%s\n' "$T/tg-all"
}

# _tp_clean_exit — после итога: inprogress удалён, run/ пуст, блокировка свободна.
_tp_clean_exit() {
    local left
    assert_no_file "$BASE/state/inprogress"
    left=$(find "$BASE/state/run" -mindepth 1 -maxdepth 1 2>/dev/null | head -n 1)
    assert_eq '' "$left" "state/run/<runid> удалён"
    flock -n "$BASE/state/lock" true || fail "блокировка state/lock не освобождена"
}

# _tp_no_restart — ни sudo, ни systemctl restart/start/stop, ни таймера проверки qcluster.
_tp_no_restart() {
    assert_eq 0 "$(calls_count '^sudo ')" "sudo"
    assert_eq 0 "$(calls_count '^systemctl .*(restart|start|stop)')" "systemctl restart/start/stop"
    assert_eq 0 "$(calls_count 'cargointer-qcheck-')" "таймер проверки qcluster"
}

# _tp_applies — число вызовов migrate --noinput (применение миграций).
_tp_applies() {
    calls_count 'manage\.py migrate --noinput$'
}

# _tp_line ERE — номер первой строки calls.log по ERE (нет — пусто).
_tp_line() {
    grep -En -m 1 -- "$1" "$STUB_DIR/calls.log" | cut -d: -f1
}

# _tp_dumps — имена файлов в backups/ (по строке, сортировка по имени).
_tp_dumps() {
    find "$BASE/backups" -mindepth 1 -maxdepth 1 -printf '%f\n' | sort
}

# _tp_prepared SHA PREV STOP EXECUTOR — state/prepared ровно с этими полями.
_tp_prepared() {
    local k got=''
    assert_file "$BASE/state/prepared"
    for k in sha previous stop executor_sha; do
        got+="${got:+$'\n'}$k=$(state_value prepared "$k")"
    done
    assert_eq "$(printf 'sha=%s\nprevious=%s\nstop=%s\nexecutor_sha=%s' "$1" "$2" "$3" "$4")" \
        "$got" "state/prepared"
    assert_eq 4 "$(grep -c . "$BASE/state/prepared")" "в state/prepared ровно 4 строки"
}

# _tp_c0 — C0 в main и current = C0 (переход через --bootstrap; миграции C0 применены).
_tp_c0() {
    C0=$(commit_c0)
    install_current "$C0"
}

# Миграции релиза: расширяющая и разрушающая (маркер стаба проверки).
readonly _TP_MIG='myprofile/migrations/0002_add.py=# добавление поля'
readonly _TP_DESTR='myprofile/migrations/0003_rm.py=# STUB-DESTRUCTIVE удаление колонки'

readonly _TP_OK_EMPTY=$'step=fetch ok\nstep=preflight ok\nstep=direction ok\nstep=build ok\nstep=check-migrations ok\nstep=plan ok\nstep=backup ok\nstep=migrate skip\nresult=6 prepared'
readonly _TP_OK_APPLIED=$'step=fetch ok\nstep=preflight ok\nstep=direction ok\nstep=build ok\nstep=check-migrations ok\nstep=plan ok\nstep=backup ok\nstep=migrate ok\nresult=6 prepared'

# --------------------------------------------------------------------------------------
# prepare: без переключения, бэкап всегда, миграции — только не в релизе с остановкой
# --------------------------------------------------------------------------------------

t_prepare_no_switch_no_restart_exit6() {
    local s1
    _tp_c0
    s1=$(commit "s1: обычный" docs/1.txt=1)
    ssh_deploy "$s1 prepare"
    _tp_expect 6 prepared
    assert_eq "$_TP_OK_EMPTY" "$(cat "$T/out")" "строки статуса (шага hold нет)"
    _tp_prepared "$s1" "$C0" 0 "$s1"
    assert_file "$BASE/state/prepared.plan"
    assert_eq '' "$(cat "$BASE/state/prepared.plan")" "prepared.plan (пустой план)"
    # Релиз собран и остаётся; current, статика и state/deployed — прежние.
    assert_file "$BASE/releases/$s1/REVISION"
    assert_link_to "$BASE/current" "$C0"
    assert_link_to "$STATIC_LINK" "$C0"
    assert_no_grep "$BASE/state/deployed" "^$s1\$"
    _tp_no_restart
    assert_eq 0 "$(calls_count 'setup_background_schedules')" "расписания"
    assert_eq 0 "$(calls_count '^curl .*healthz')" "проверка жизни"
    assert_grep "$(_tp_tg_all)" 'выполните шаги из deploy/manual/… и Run workflow mode=finish \(или mode=abort\)'
    assert_grep "$(_tp_tg_all)" "${s1:0:7}"
    _tp_clean_exit
    return 0
}

t_prepare_always_backup() {
    local s1 dump
    _tp_c0
    s1=$(commit "s1: обычный" docs/1.txt=1)
    ssh_deploy "$s1 prepare"
    _tp_expect 6 prepared "пустой план"
    # Пустой план: в auto бэкап пропускается, в prepare — всегда.
    assert_eq 1 "$(calls_count '^pg_dump ')" "pg_dump при пустом плане"
    assert_eq 0 "$(_tp_applies)" "migrate при пустом плане"
    assert_eq 'step=backup ok' "$(grep '^step=backup' "$T/out")" "шаг backup"
    dump=$(_tp_dumps)
    [[ $dump =~ ^[0-9]{8}T[0-9]{6}Z-${s1:0:7}\.dump$ ]] || fail "дамп «$dump» не <UTC>-<short>.dump"
    assert_eq 600 "$(stat -c %a "$BASE/backups/$dump")" "права дампа"
    return 0
}

t_prepare_applies_expanding_migrations() {
    local m1
    _tp_c0
    m1=$(commit "m1: миграция" "$_TP_MIG")
    ssh_deploy "$m1 prepare"
    _tp_expect 6 prepared "расширяющая миграция"
    assert_eq "$_TP_OK_APPLIED" "$(cat "$T/out")" "строки статуса"
    _tp_prepared "$m1" "$C0" 0 "$m1"
    assert_eq 'myprofile.0002_add' "$(cat "$BASE/state/prepared.plan")" "prepared.plan"
    assert_eq 1 "$(calls_count '^pg_dump ')" "pg_dump"
    assert_eq 1 "$(_tp_applies)" "migrate --noinput"
    [[ $(_tp_line '^pg_dump ') -lt $(_tp_line 'manage\.py migrate --noinput$') ]] || fail "pg_dump не раньше migrate"
    assert_grep "$STUB_DIR/applied" '^myprofile\.0002_add$'
    assert_link_to "$BASE/current" "$C0"
    _tp_no_restart
    _tp_clean_exit
    return 0
}

t_prepare_destructive_applies_nothing() {
    local d1 appr before
    _tp_c0
    appr="$(cat "$T/work/deploy/migration_approvals.txt")"$'\n'"myprofile.0003_rm destructive-ok удаление колонки"
    # В одном диапазоне — расширяющая и разрушающая с отметкой и ручной файл: не применяется ни одна.
    d1=$(commit "d1: удаление колонки" "$_TP_MIG" "$_TP_DESTR" "deploy/migration_approvals.txt=$appr" \
        "deploy/manual/2026-12-15-rm.txt=Шаг 1: выгрузить колонку до finish")
    before=$(cat "$STUB_DIR/applied")
    ssh_deploy "$d1 prepare"
    _tp_expect 6 prepared "релиз с остановкой (destructive-ok)"
    assert_eq "$_TP_OK_EMPTY" "$(cat "$T/out")" "строки статуса (migrate — skip)"
    # Серверная проверка выполнена и прошла (разрушающая с отметкой допустима в prepare).
    assert_eq 1 "$(calls_count 'check_migrations\.py --server')" "check_migrations.py --server"
    _tp_prepared "$d1" "$C0" 1 "$d1"
    assert_eq "$(printf 'myprofile.0002_add\nmyprofile.0003_rm')" "$(cat "$BASE/state/prepared.plan")" "prepared.plan"
    assert_eq "$before" "$(cat "$STUB_DIR/applied")" "applied не изменился"
    assert_eq 0 "$(_tp_applies)" "migrate --noinput"
    assert_eq 1 "$(calls_count '^pg_dump ')" "бэкап — всегда"
    assert_grep "$(_tp_tg_all)" 'deploy/manual/2026-12-15-rm\.txt'
    assert_grep "$(_tp_tg_all)" 'Шаг 1: выгрузить колонку до finish'
    assert_grep "$(_tp_tg_all)" 'myprofile\.0003_rm'
    assert_file "$BASE/releases/$d1/REVISION"
    assert_link_to "$BASE/current" "$C0"
    _tp_no_restart
    _tp_clean_exit
    return 0
}

t_prepare_third_party_applies_nothing() {
    local m1 before
    _tp_c0
    printf 'django_q.0099_x\n' >"$STUB_DIR/thirdparty"
    m1=$(commit "m1: обновлён пакет и миграция" "$_TP_MIG")
    before=$(cat "$STUB_DIR/applied")
    ssh_deploy "$m1 prepare"
    _tp_expect 6 prepared "миграции сторонних пакетов"
    assert_eq "$_TP_OK_EMPTY" "$(cat "$T/out")" "строки статуса (migrate — skip)"
    _tp_prepared "$m1" "$C0" 1 "$m1"
    assert_eq "$(printf 'django_q.0099_x\nmyprofile.0002_add')" "$(cat "$BASE/state/prepared.plan")" "prepared.plan"
    assert_eq "$before" "$(cat "$STUB_DIR/applied")" "applied не изменился"
    assert_eq 0 "$(_tp_applies)" "migrate --noinput"
    assert_eq 1 "$(calls_count '^pg_dump ')" "бэкап — всегда"
    assert_grep "$(_tp_tg_all)" 'django_q\.0099_x'
    assert_link_to "$BASE/current" "$C0"
    _tp_no_restart
    _tp_clean_exit
    return 0
}

# --------------------------------------------------------------------------------------
# Пока есть prepared: второй prepare — отказ, auto — задержка
# --------------------------------------------------------------------------------------

t_prepare_second_prepare_refused() {
    local s1 s2 saved
    _tp_c0
    s1=$(commit "s1: обычный" docs/1.txt=1)
    ssh_deploy "$s1 prepare"
    _tp_expect 6 prepared "первый prepare"
    saved=$(cat "$BASE/state/prepared")
    s2=$(commit "s2: следующий" docs/2.txt=2)
    : >"$STUB_DIR/calls.log"
    ssh_deploy "$s2 prepare"
    _tp_expect 2 refused "второй prepare"
    assert_eq $'step=fetch fail\nresult=2 refused' "$(cat "$T/out")" "отказ до шагов 1–3"
    assert_grep "$(_tp_log)" "уже подготовлен релиз ${s1:0:7}"
    assert_grep "$(_tp_tg_all)" "уже подготовлен релиз ${s1:0:7}"
    assert_eq 0 "$(calls_count '^df ')" "сборки нет"
    assert_eq 0 "$(calls_count '^(pg_dump|psql) ')" "к БД не обращались"
    assert_no_file "$BASE/releases/$s2"
    assert_eq "$saved" "$(cat "$BASE/state/prepared")" "state/prepared не тронут"
    assert_file "$BASE/releases/$s1/REVISION"
    _tp_clean_exit
    # Тот же SHA ещё раз — тоже отказ, подготовленный релиз не удаляется.
    ssh_deploy "$s1 prepare"
    _tp_expect 2 refused "повторный prepare того же SHA"
    assert_eq "$saved" "$(cat "$BASE/state/prepared")" "state/prepared не тронут"
    assert_file "$BASE/releases/$s1/REVISION"
    assert_file "$BASE/state/prepared.plan"
    assert_link_to "$BASE/current" "$C0"
    _tp_no_restart
    _tp_clean_exit
    return 0
}

t_prepare_auto_with_prepared_held() {
    local s1 s2 saved
    _tp_c0
    s1=$(commit "s1: обычный" docs/1.txt=1)
    ssh_deploy "$s1 prepare"
    _tp_expect 6 prepared
    saved=$(cat "$BASE/state/prepared")
    s2=$(commit "s2: пуш во время ручного релиза" docs/2.txt=2)
    : >"$STUB_DIR/calls.log"
    ssh_deploy "$s2 auto"
    _tp_expect 5 held "auto при prepared"
    assert_eq $'step=fetch ok\nresult=5 held' "$(cat "$T/out")" "задержка до шагов 1–3"
    assert_grep "$(_tp_log)" "задержан: идёт ручной релиз ${s1:0:7}"
    assert_grep "$(_tp_tg_all)" "задержан: идёт ручной релиз ${s1:0:7}"
    assert_eq 0 "$(calls_count '^df ')" "сборки нет"
    assert_eq 0 "$(calls_count '^(pg_dump|psql) ')" "к БД не обращались"
    assert_eq "$saved" "$(cat "$BASE/state/prepared")" "state/prepared не тронут"
    assert_file "$BASE/releases/$s1/REVISION"
    assert_link_to "$BASE/current" "$C0"
    _tp_no_restart
    _tp_clean_exit
    # auto на сам подготовленный SHA — тоже задержка; его релиз не удаляется.
    ssh_deploy "$s1 auto"
    _tp_expect 5 held "auto на подготовленный SHA"
    assert_file "$BASE/releases/$s1/REVISION"
    assert_eq "$saved" "$(cat "$BASE/state/prepared")" "state/prepared не тронут"
    _tp_clean_exit
    return 0
}

t_prepare_auto_same_sha_with_prepared_held() {
    local s1
    _tp_c0
    s1=$(commit "s1: обычный" docs/1.txt=1)
    ssh_deploy "$s1 prepare"
    _tp_expect 6 prepared
    : >"$STUB_DIR/calls.log"
    # sha == current: без prepared это 0 noop; при prepared — 5 held (job зелёный, но не «выкачено»).
    ssh_deploy "$C0 auto"
    _tp_expect 5 held "auto на current при prepared"
    assert_eq $'step=fetch ok\nresult=5 held' "$(cat "$T/out")" "задержка до шага 2"
    assert_grep "$(_tp_log)" "задержан: идёт ручной релиз ${s1:0:7}"
    assert_file "$BASE/state/prepared"
    assert_link_to "$BASE/current" "$C0"
    _tp_no_restart
    _tp_clean_exit
    return 0
}

# --------------------------------------------------------------------------------------
# Провал до записи prepared
# --------------------------------------------------------------------------------------

t_prepare_backup_fail_exit3_no_prepared() {
    local m1
    _tp_c0
    m1=$(commit "m1: миграция" "$_TP_MIG")
    STUB_PGDUMP_FAIL=1 ssh_deploy "$m1 prepare"
    _tp_expect 3 not-deployed "pg_dump упал"
    assert_eq 'step=backup fail' "$(grep '^step=backup' "$T/out")" "шаг backup"
    assert_eq 0 "$(_tp_applies)" "migrate"
    assert_no_file "$BASE/state/prepared"
    assert_no_file "$BASE/state/prepared.plan"
    assert_no_file "$BASE/releases/$m1"
    assert_link_to "$BASE/current" "$C0"
    _tp_no_restart
    _tp_clean_exit
    return 0
}

t_prepare_unmarked_destructive_refused() {
    local d1
    _tp_c0
    d1=$(commit "d1: удаление без отметки" "$_TP_DESTR")
    ssh_deploy "$d1 prepare"
    _tp_expect 2 refused "непомеченная разрушающая"
    assert_eq $'step=fetch ok\nstep=preflight ok\nstep=direction ok\nstep=build ok\nstep=check-migrations fail\nresult=2 refused' \
        "$(cat "$T/out")" "строки статуса"
    assert_grep "$(_tp_tg_all)" 'одобрите строкой в deploy/migration_approvals\.txt через PR или исправьте миграцию'
    assert_eq 0 "$(calls_count '^pg_dump ')" "pg_dump"
    assert_no_file "$BASE/state/prepared"
    assert_no_file "$BASE/releases/$d1"
    assert_link_to "$BASE/current" "$C0"
    _tp_no_restart
    _tp_clean_exit
    return 0
}
