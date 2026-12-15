#!/usr/bin/env bash
# Тесты шага миграций исполнителя (Задача 11, спека «Исполнитель», шаг 7): серверная проверка
# check_migrations.py --server (копия релиза, его venv), migrate --plan, задержка по миграциям
# сторонних пакетов, бэкап pg_dump (место, права, ротация, пароль только в окружении) и migrate.
# Переключение (Задача 12) настоящее: `auto`, прошедший миграции, заканчивается 0 deployed.
# Раннер: bash deploy/tests/test_deploy.sh migrate_

# --------------------------------------------------------------------------------------
# Помощники (префикс _tm_)
# --------------------------------------------------------------------------------------

_tm_log() {
    printf '%s\n' "$BASE/shared/logs/deploy.log"
}

# _tm_expect CODE WORD [ОПИСАНИЕ] — код и итоговая строка последнего запуска обёртки.
_tm_expect() {
    local rc
    rc=$(cat "$T/code")
    [[ $rc == "$1" ]] ||
        fail "код выхода $rc, ожидался $1${3:+ ($3)}; out: $(_short "$T/out"); журнал: $(tail -n 8 "$(_tm_log)" | tr '\n' '|')"
    assert_eq "result=$1 $2" "$(tail -n 1 "$T/out")" "итог${3:+ ($3)}"
    assert_only_status_lines "$T/out"
    assert_eq '' "$(cat "$T/err")" "stderr${3:+ ($3)}"
}

# _tm_tg_all — все сообщения Telegram теста одним файлом; печатает путь.
_tm_tg_all() {
    local f
    : >"$T/tg-all"
    for f in "$STUB_DIR"/tg/*.txt; do
        if [[ -f $f ]]; then cat "$f" >>"$T/tg-all"; fi
    done
    printf '%s\n' "$T/tg-all"
}

# _tm_clean_exit — после итога: inprogress удалён, run/ пуст, блокировка свободна.
_tm_clean_exit() {
    local left
    assert_no_file "$BASE/state/inprogress"
    left=$(find "$BASE/state/run" -mindepth 1 -maxdepth 1 2>/dev/null | head -n 1)
    assert_eq '' "$left" "state/run/<runid> удалён"
    flock -n "$BASE/state/lock" true || fail "блокировка state/lock не освобождена"
}

# _tm_no_worktree SHA — релиза SHA нет ни на диске, ни в списке worktree repo.git.
_tm_no_worktree() {
    assert_no_file "$BASE/releases/$1"
    git -C "$BASE/repo.git" worktree list --porcelain >"$T/wt.list" 2>&1 || fail "git worktree list"
    assert_no_grep "$T/wt.list" "releases/$1"
}

# _tm_no_db — ни pg_dump, ни migrate (в том числе --plan), ни psql.
_tm_no_db() {
    assert_eq 0 "$(calls_count '^(pg_dump|psql) ')" "pg_dump/psql"
    assert_eq 0 "$(calls_count 'manage\.py migrate')" "migrate"
}

# _tm_no_restart — до переключения ничего не перезапускается (systemctl --user is-active своего
# юнита опрашивает обёртка — это не перезапуск).
_tm_no_restart() {
    assert_eq 0 "$(calls_count '^sudo ')" "sudo"
    assert_eq 0 "$(calls_count '^systemctl .*(restart|start|stop)')" "systemctl restart/start/stop"
}

# _tm_applies N — migrate --noinput вызван N раз.
_tm_applies() {
    calls_count 'manage\.py migrate --noinput$'
}

# _tm_line ERE — номер первой строки calls.log по ERE (нет — пусто).
_tm_line() {
    grep -En -m 1 -- "$1" "$STUB_DIR/calls.log" | cut -d: -f1
}

# _tm_dumps — имена файлов в backups/ (по строке, сортировка по имени).
_tm_dumps() {
    find "$BASE/backups" -mindepth 1 -maxdepth 1 -printf '%f\n' | sort
}

# _tm_c0 — C0 в main и current = C0 (переход через --bootstrap; миграции C0 применены).
_tm_c0() {
    C0=$(commit_c0)
    install_current "$C0"
}

# Миграция, которую добавляет релиз (не разрушающая).
readonly _TM_MIG='myprofile/migrations/0002_add.py=# добавление поля'

readonly _TM_OK_PENDING=$'step=fetch ok\nstep=preflight ok\nstep=direction ok\nstep=hold ok\nstep=build ok\nstep=check-migrations ok\nstep=plan ok\nstep=backup ok\nstep=migrate ok\nstep=switch ok\nstep=restart ok\nstep=schedules ok\nstep=health ok\nstep=cleanup ok\nresult=0 deployed'
readonly _TM_OK_EMPTY=$'step=fetch ok\nstep=preflight ok\nstep=direction ok\nstep=hold ok\nstep=build ok\nstep=check-migrations ok\nstep=plan ok\nstep=backup skip\nstep=migrate skip\nstep=switch ok\nstep=restart ok\nstep=schedules ok\nstep=health ok\nstep=cleanup ok\nresult=0 deployed'

# _tm_direct MARKER SHA FUNC... — функции исполнителя (common, modes, build, migrate) в отдельном
# bash с MODE=auto, PREVIOUS = current: сборка SHA, затем FUNC с аргументами (REL PREV SHA
# подставляются как {rel} {prev} {sha}); FUNC вернулся — создаётся файл MARKER. Вывод исполнителя
# — в deploy.log (load_config); код — возвращается.
_tm_direct() {
    local marker=$1 sha=$2
    shift 2
    # shellcheck disable=SC2016  # $… раскрывает вызываемый bash
    bash -c '
        set -Eeuo pipefail
        d=$1 marker=$2 sha=$3
        shift 3
        . "$d/common.sh"; . "$d/modes.sh"; . "$d/build.sh"; . "$d/migrate.sh"
        load_config
        export DJANGO_SETTINGS_MODULE=cargo.settings
        RUNID=20261215000000-abcdef SHA=$sha MODE=auto PREVIOUS=$(sha_of_current)
        mkdir -p "$STATE/run/$RUNID"
        CUR_STEP=fetch
        inprogress_write
        build_release "$SHA"
        args=()
        for a in "$@"; do
            a=${a//\{rel\}/$BASE/releases/$SHA}
            a=${a//\{prev\}/$PREVIOUS}
            a=${a//\{sha\}/$SHA}
            args+=("$a")
        done
        "${args[@]}"
        : >"$marker"
    ' _ "$REPO_ROOT/deploy/lib" "$marker" "$sha" "$@" </dev/null >"$T/direct.out" 2>&1
}

# --------------------------------------------------------------------------------------
# Бэкап и migrate
# --------------------------------------------------------------------------------------

t_migrate_backup_only_when_pending() {
    local s1 m2 rel dump
    _tm_c0
    # Без новых миграций: план пуст → ни pg_dump, ни migrate; backup и migrate — skip.
    s1=$(commit "s1: обычный" docs/1.txt=1)
    ssh_deploy "$s1 auto"
    _tm_expect 0 deployed "пустой план"
    assert_eq "$_TM_OK_EMPTY" "$(cat "$T/out")" "строки статуса (пустой план)"
    assert_eq 1 "$(calls_count "manage\\.py migrate --plan\$")" "migrate --plan"
    assert_eq 0 "$(calls_count '^pg_dump ')" "pg_dump при пустом плане"
    assert_eq 0 "$(_tm_applies)" "migrate при пустом плане"
    assert_eq '' "$(_tm_dumps)" "backups/ пуст"
    _tm_clean_exit

    # Новая миграция: pg_dump, затем migrate с lock_timeout из релиза, затем перезапуск.
    : >"$STUB_DIR/calls.log"
    m2=$(commit "m2: миграция" "$_TM_MIG")
    rel=$BASE/releases/$m2
    ssh_deploy "$m2 auto"
    _tm_expect 0 deployed "миграция применена"
    assert_eq "$_TM_OK_PENDING" "$(cat "$T/out")" "строки статуса (есть миграция)"
    assert_eq 1 "$(calls_count '^pg_dump ')" "pg_dump"
    assert_eq 1 "$(_tm_applies)" "migrate --noinput"
    assert_eq 1 "$(calls_count "^venv-python DSM=cargo\\.settings cwd=$rel PGOPTIONS=-c lock_timeout=10s $rel/manage\\.py migrate --noinput\$")" \
        "migrate из релиза, DSM=cargo.settings, PGOPTIONS=-c lock_timeout=10s"
    [[ $(_tm_line '^pg_dump ') -lt $(_tm_line 'manage\.py migrate --noinput$') ]] || fail "pg_dump не раньше migrate"
    dump=$(_tm_dumps)
    [[ $dump =~ ^[0-9]{8}T[0-9]{6}Z-${m2:0:7}\.dump$ ]] || fail "имя дампа «$dump» не <UTC>-<short>.dump"
    assert_grep "$STUB_DIR/calls.log" "^pg_dump PGPASSWORD=set -Fc -h 127\\.0\\.0\\.1 -p 5432 -U cargo -d cargo -f $BASE/backups/$dump\\.partial\$"
    assert_grep "$STUB_DIR/applied" '^myprofile\.0002_add$'
    [[ $(_tm_line 'manage\.py migrate --noinput$') -lt $(_tm_line '^sudo ') ]] || fail "migrate не раньше перезапуска"
    _tm_clean_exit
    assert_link_to "$BASE/current" "$m2"
    return 0
}

t_migrate_dump_mode_600() {
    local m1 dump
    _tm_c0
    chmod 755 "$BASE/backups" || fail chmod
    m1=$(commit "m1: миграция" "$_TM_MIG")
    (umask 022 && ssh_deploy "$m1 auto")
    _tm_expect 0 deployed
    dump=$(_tm_dumps)
    [[ -n $dump && $dump != *$'\n'* ]] || fail "ожидался один дамп, есть: «$dump»"
    assert_eq 600 "$(stat -c %a "$BASE/backups/$dump")" "права дампа"
    assert_eq 700 "$(stat -c %a "$BASE/backups")" "права backups/"
    return 0
}

t_migrate_low_disk_backup_fails_before_migrate() {
    local m1
    _tm_c0
    m1=$(commit "m1: миграция" "$_TM_MIG")
    STUB_DF_BACKUP_KB=10 ssh_deploy "$m1 auto"
    _tm_expect 3 not-deployed "мало места в backups/"
    assert_eq $'step=fetch ok\nstep=preflight ok\nstep=direction ok\nstep=hold ok\nstep=build ok\nstep=check-migrations ok\nstep=plan ok\nstep=backup fail\nresult=3 not-deployed' \
        "$(cat "$T/out")" "строки статуса"
    assert_eq 1 "$(calls_count "^df -Pk $BASE/backups\$")" "df backups/"
    assert_eq 0 "$(calls_count '^pg_dump ')" "pg_dump"
    assert_eq 0 "$(_tm_applies)" "migrate"
    assert_eq '' "$(_tm_dumps)" "дампа нет"
    assert_grep "$(_tm_log)" 'мало места'
    assert_grep "$(_tm_tg_all)" 'шаг: backup'
    _tm_no_worktree "$m1"
    _tm_no_restart
    _tm_clean_exit
    assert_link_to "$BASE/current" "$C0"
    assert_link_to "$STATIC_LINK" "$C0"
    return 0
}

t_migrate_backup_space_twice_last_dump() {
    local m1
    _tm_c0
    conf_set MIN_FREE_KB_BACKUP 10
    # Последний дамп — 100 КБ: нужно ≥ 200 КБ; свободно 150 → провал до pg_dump.
    truncate -s 100K "$BASE/backups/20261201T000000Z-aaaaaaa.dump" || fail truncate
    m1=$(commit "m1: миграция" "$_TM_MIG")
    STUB_DF_BACKUP_KB=150 ssh_deploy "$m1 auto"
    _tm_expect 3 not-deployed "меньше 2× последнего дампа"
    assert_eq 0 "$(calls_count '^pg_dump ')" "pg_dump"
    assert_eq 0 "$(_tm_applies)" "migrate"
    assert_grep "$(_tm_log)" 'нужно не меньше 200 КБ'
    _tm_no_worktree "$m1"
    # 250 КБ хватает (порог из конфига 10 КБ < 2 × 100 КБ).
    STUB_DF_BACKUP_KB=250 ssh_deploy "$m1 auto"
    _tm_expect 0 deployed "места хватает"
    assert_eq 1 "$(calls_count '^pg_dump ')" "pg_dump"
    assert_eq 1 "$(_tm_applies)" "migrate"
    return 0
}

t_migrate_fail_exit3_current_untouched() {
    local m1
    _tm_c0
    m1=$(commit "m1: миграция" "$_TM_MIG")
    STUB_MIGRATE_FAIL=1 ssh_deploy "$m1 auto"
    _tm_expect 3 not-deployed "migrate упал"
    assert_eq $'step=fetch ok\nstep=preflight ok\nstep=direction ok\nstep=hold ok\nstep=build ok\nstep=check-migrations ok\nstep=plan ok\nstep=backup ok\nstep=migrate fail\nresult=3 not-deployed' \
        "$(cat "$T/out")" "строки статуса"
    assert_eq 1 "$(calls_count '^pg_dump ')" "бэкап сделан до migrate"
    assert_eq 1 "$(_tm_applies)" "migrate вызван"
    assert_no_grep "$STUB_DIR/applied" '^myprofile\.0002_add$'
    assert_grep "$(_tm_tg_all)" 'шаг: migrate'
    _tm_no_worktree "$m1"
    _tm_no_restart
    _tm_clean_exit
    assert_link_to "$BASE/current" "$C0"
    assert_link_to "$STATIC_LINK" "$C0"
    [[ -n $(_tm_dumps) ]] || fail "дамп шага бэкапа остаётся"
    return 0
}

# --------------------------------------------------------------------------------------
# Серверная проверка миграций
# --------------------------------------------------------------------------------------

t_migrate_server_check_unmarked_remove_field() {
    local d1
    _tm_c0
    d1=$(commit "d1: удаление поля" 'myprofile/migrations/0002_rm.py=# STUB-DESTRUCTIVE')
    ssh_deploy "$d1 auto"
    _tm_expect 2 refused "непомеченная разрушающая"
    assert_eq $'step=fetch ok\nstep=preflight ok\nstep=direction ok\nstep=hold ok\nstep=build ok\nstep=check-migrations fail\nresult=2 refused' \
        "$(cat "$T/out")" "строки статуса"
    assert_grep "$(_tm_tg_all)" 'одобрите строкой в deploy/migration_approvals\.txt через PR или исправьте миграцию'
    # stderr проверки — в журнал и в Telegram.
    assert_grep "$(_tm_tg_all)" 'myprofile\.0002_rm destructive-ok'
    assert_grep "$(_tm_log)" 'myprofile\.0002_rm destructive-ok'
    _tm_no_db
    _tm_no_worktree "$d1"
    _tm_no_restart
    _tm_clean_exit
    assert_link_to "$BASE/current" "$C0"
    return 0
}

t_migrate_server_check_runs_before_db() {
    local m1 rel chk
    _tm_c0
    m1=$(commit "m1: миграция" "$_TM_MIG")
    rel=$BASE/releases/$m1
    ssh_deploy "$m1 auto"
    _tm_expect 0 deployed
    # Копия проверки из релиза, его venv, прод-настройки, cwd = релиз, диапазон previous..sha.
    assert_eq 1 "$(calls_count "^venv-python DSM=cargo\\.settings cwd=$rel $rel/deploy/check_migrations\\.py --server --base $C0 --head $m1\$")" \
        "check_migrations.py --server релиза"
    assert_eq 1 "$(calls_count 'check_migrations\.py')" "проверка — один раз"
    chk=$(_tm_line 'check_migrations\.py --server')
    [[ -n $chk ]] || fail "нет вызова check_migrations.py --server"
    [[ $chk -lt $(_tm_line '^pg_dump ') ]] || fail "check_migrations.py не раньше pg_dump"
    [[ $chk -lt $(_tm_line 'manage\.py migrate') ]] || fail "check_migrations.py не раньше migrate (--plan)"
    assert_eq 0 "$(calls_count '^psql ')" "psql не вызывается"
    return 0
}

t_migrate_after_approval_line_held() {
    local d2 appr rc
    _tm_c0
    commit "d1: удаление поля" 'myprofile/migrations/0002_rm.py=# STUB-DESTRUCTIVE' >/dev/null
    appr="$(cat "$T/work/deploy/migration_approvals.txt")"$'\n'"myprofile.0002_rm destructive-ok удаление колонки"
    d2=$(commit "d2: отметка" "deploy/migration_approvals.txt=$appr")
    # Тот же диапазон C0..d2 с отметкой destructive-ok в голове: задержка (шаг 4 hold).
    ssh_deploy "$d2 auto"
    _tm_expect 5 held "destructive-ok"
    _tm_no_db
    _tm_no_worktree "$d2"
    _tm_clean_exit
    assert_link_to "$BASE/current" "$C0"

    # Страховка шага 7 (без шага 4): после сборки серверная проверка проходит (отметка есть),
    # но в auto диапазон с destructive-ok → 5 held, релиз удалён, к БД не обращались.
    : >"$STUB_DIR/calls.log"
    _tm_direct "$T/direct.end" "$d2" server_check_migrations '{rel}' '{prev}' '{sha}'
    rc=$?
    assert_eq 5 "$rc" "страховка: код; $(_short "$T/direct.out"); журнал: $(tail -n 5 "$(_tm_log)" | tr '\n' '|')"
    assert_no_file "$T/direct.end"
    assert_eq 1 "$(calls_count 'check_migrations\.py --server')" "проверка выполнена"
    assert_eq 'result=5 held' "$(tail -n 1 "$BASE/state/status.20261215000000-abcdef")" "итог страховки"
    _tm_no_db
    _tm_no_worktree "$d2"
    assert_no_file "$BASE/state/inprogress"
    assert_link_to "$BASE/current" "$C0"
    return 0
}

t_migrate_third_party_auto_held() {
    local s1
    _tm_c0
    printf 'django_q.0099_x\n' >"$STUB_DIR/thirdparty"
    s1=$(commit "s1: обновлён пакет" docs/1.txt=1)
    ssh_deploy "$s1 auto"
    _tm_expect 5 held "миграции сторонних пакетов"
    assert_eq $'step=fetch ok\nstep=preflight ok\nstep=direction ok\nstep=hold ok\nstep=build ok\nstep=check-migrations ok\nstep=plan ok\nresult=5 held' \
        "$(cat "$T/out")" "строки статуса"
    assert_grep "$(_tm_tg_all)" 'задержан: миграции сторонних пакетов'
    assert_grep "$(_tm_tg_all)" 'django_q\.0099_x'
    assert_grep "$(_tm_tg_all)" 'mode=prepare'
    assert_eq 0 "$(calls_count '^pg_dump ')" "pg_dump"
    assert_eq 0 "$(_tm_applies)" "migrate"
    _tm_no_worktree "$s1"
    _tm_no_restart
    _tm_clean_exit
    assert_link_to "$BASE/current" "$C0"
    return 0
}

# --------------------------------------------------------------------------------------
# Ротация дампов, пароль, вход по peer
# --------------------------------------------------------------------------------------

t_migrate_dump_rotation() {
    local m1 i own
    _tm_c0
    for i in 40 41 42 43 44 45 46; do
        touch -d "$i days ago" "$BASE/backups/old-$i.dump" || fail touch
    done
    touch -d '1 day ago' "$BASE/backups/fresh.dump" || fail touch
    m1=$(commit "m1: миграция" "$_TM_MIG")
    ssh_deploy "$m1 auto"
    _tm_expect 0 deployed
    own=$(_tm_dumps | grep -E "^[0-9]{8}T[0-9]{6}Z-${m1:0:7}\\.dump\$") || fail "нет дампа запуска"
    # Остаются 5 последних (fresh и 4 младших старых) и дамп запуска; старше 30 дней сверх 5 — удалены.
    assert_eq "$(printf '%s\n' "$own" fresh.dump old-40.dump old-41.dump old-42.dump old-43.dump | sort)" \
        "$(_tm_dumps)" "дампы после ротации"
    return 0
}

t_migrate_dump_rotation_keeps_young() {
    local m1 m2 i
    _tm_c0
    for i in 1 2 3 4 5 6 7; do
        touch -d "$i days ago" "$BASE/backups/young-$i.dump" || fail touch
    done
    m1=$(commit "m1: миграция" "$_TM_MIG")
    ssh_deploy "$m1 auto"
    _tm_expect 0 deployed
    # Сверх 5 последних, но моложе DUMP_MAX_AGE_DAYS — не удаляются.
    assert_eq 8 "$(_tm_dumps | wc -l)" "7 молодых + дамп запуска"
    # Порог возраста и число — из конфига.
    conf_set DUMP_KEEP 2
    conf_set DUMP_MAX_AGE_DAYS 3
    m2=$(commit "m2: ещё миграция" 'myprofile/migrations/0003_more.py=# ещё поле')
    ssh_deploy "$m2 auto"
    _tm_expect 0 deployed "второй выкат с порогами из конфига"
    # Второй запуск: 2 последних (кроме своего) — дамп m1 и young-1; сверх них удаляются только
    # старше 3 дней (young-3…7); young-2 (2 дня) остаётся; свой дамп — всегда.
    assert_eq 0 "$(_tm_dumps | grep -c '^young-[3-7]\.dump$')" "старше порога сверх DUMP_KEEP"
    assert_eq 2 "$(_tm_dumps | grep -c '^young-[12]\.dump$')" "моложе порога"
    assert_eq 2 "$(_tm_dumps | grep -cE '^[0-9]{8}T')" "оба дампа запусков"
    return 0
}

t_migrate_pgpassword_not_in_argv() {
    local m1
    _tm_c0
    m1=$(commit "m1: миграция" "$_TM_MIG")
    ssh_deploy "$m1 auto"
    _tm_expect 0 deployed
    assert_eq 1 "$(calls_count '^pg_dump PGPASSWORD=set ')" "PGPASSWORD — в окружении pg_dump"
    assert_no_grep "$STUB_DIR/calls.log" 'pg-pass-456'
    assert_no_grep "$(_tm_log)" 'pg-pass-456'
    assert_no_grep "$(_tm_tg_all)" 'pg-pass-456'
    # Только pg_dump видит пароль: в окружении migrate и проверки его нет.
    assert_eq 0 "$(calls_count '^venv-python .*PGPASSWORD')" "PGPASSWORD у python"
    return 0
}

t_migrate_pg_dump_peer_without_host() {
    local m1
    _tm_c0
    sed -i -e 's/^DB_HOST=.*/DB_HOST=/' -e 's/^DB_PASSWORD=.*/DB_PASSWORD=/' "$BASE/shared/.env" || fail sed
    m1=$(commit "m1: миграция" "$_TM_MIG")
    ssh_deploy "$m1 auto"
    _tm_expect 0 deployed
    assert_grep "$STUB_DIR/calls.log" "^pg_dump PGPASSWORD=unset -Fc -p 5432 -U cargo -d cargo -f $BASE/backups/"
    assert_no_grep "$STUB_DIR/calls.log" '^pg_dump .* -h '
    return 0
}

t_migrate_pg_dump_fail_before_migrate() {
    local m1
    _tm_c0
    m1=$(commit "m1: миграция" "$_TM_MIG")
    STUB_PGDUMP_FAIL=1 ssh_deploy "$m1 auto"
    _tm_expect 3 not-deployed "pg_dump упал"
    assert_eq 'step=backup fail' "$(grep '^step=backup' "$T/out")" "шаг backup"
    assert_eq 0 "$(_tm_applies)" "migrate"
    assert_eq '' "$(_tm_dumps)" "неполный дамп удалён"
    _tm_no_worktree "$m1"
    _tm_clean_exit
    assert_link_to "$BASE/current" "$C0"
    return 0
}

# _tm_backups_nonempty — в backups/ есть хоть один файл (для wait_until).
_tm_backups_nonempty() {
    [[ -n $(_tm_dumps) ]]
}

t_migrate_killed_pg_dump_leaves_no_dump() {
    local m1
    _tm_c0
    conf_set MIN_FREE_KB_BACKUP 10
    m1=$(commit "m1: миграция" "$_TM_MIG")
    # Исполнитель убит, пока pg_dump пишет (OOM/SIGKILL): pg_dump дописывает обрывок 100 КБ.
    STUB_SIGNAL_ON=pg_dump STUB_SIGNAL=KILL STUB_PGDUMP_SIZE_KB=100 ssh_deploy "$m1 auto"
    _tm_expect 4 executor-died "убит в pg_dump"
    wait_until 10 _tm_backups_nonempty || fail "pg_dump не дописал файл"
    # Обрывок не выглядит дампом: ни одного *.dump (ротация, проверка места, восстановление).
    assert_eq 0 "$(_tm_dumps | grep -c '\.dump$')" "обрывок под именем *.dump: $(_tm_dumps | tr '\n' ' ')"
    # Прерванный выкат разбирает abort (Задача 13); здесь — вручную.
    rm -f "$BASE/state/inprogress"
    : >"$STUB_DIR/calls.log"
    # Следующий запуск: обрывок удалён и не учтён в «2 × последний дамп» (иначе нужно 200 КБ).
    STUB_DF_BACKUP_KB=150 ssh_deploy "$m1 auto"
    _tm_expect 0 deployed "обрывок не учитывается"
    assert_eq 1 "$(_tm_applies)" "migrate"
    assert_eq 0 "$(_tm_dumps | grep -c '\.partial$')" "обрывок удалён"
    assert_eq 1 "$(_tm_dumps | grep -cE "^[0-9]{8}T[0-9]{6}Z-${m1:0:7}\\.dump\$")" "только дамп второго запуска"
    assert_eq 1 "$(_tm_dumps | wc -l)" "в backups/ только готовый дамп"
    return 0
}

t_migrate_pg_dump_fail_after_write_no_dump() {
    local m1
    _tm_c0
    m1=$(commit "m1: миграция" "$_TM_MIG")
    STUB_PGDUMP_FAIL_AFTER_WRITE=1 ssh_deploy "$m1 auto"
    _tm_expect 3 not-deployed "pg_dump записал обрывок и упал"
    assert_eq 0 "$(_tm_applies)" "migrate"
    assert_eq '' "$(_tm_dumps)" "ни дампа, ни обрывка"
    _tm_no_worktree "$m1"
    return 0
}

t_migrate_stale_partial_removed_not_counted() {
    local m1 own
    _tm_c0
    conf_set MIN_FREE_KB_BACKUP 10
    # Обрывок прошлого запуска (100 КБ) и настоящий дамп (1 КБ): нужно max(2 × 1, 10) КБ.
    truncate -s 100K "$BASE/backups/20261201T000000Z-bbbbbbb.dump.partial" || fail truncate
    touch -d '2 days ago' "$BASE/backups/20261201T000000Z-bbbbbbb.dump.partial" || fail touch
    truncate -s 1K "$BASE/backups/20261130T000000Z-ccccccc.dump" || fail truncate
    touch -d '3 days ago' "$BASE/backups/20261130T000000Z-ccccccc.dump" || fail touch
    m1=$(commit "m1: миграция" "$_TM_MIG")
    STUB_DF_BACKUP_KB=150 ssh_deploy "$m1 auto"
    _tm_expect 0 deployed "обрывок не учтён в проверке места"
    assert_eq 1 "$(calls_count '^pg_dump ')" "pg_dump"
    own=$(_tm_dumps | grep -E "^[0-9]{8}T[0-9]{6}Z-${m1:0:7}\\.dump\$") || fail "нет дампа запуска"
    assert_eq "$(printf '%s\n' 20261130T000000Z-ccccccc.dump "$own" | sort)" "$(_tm_dumps)" \
        "обрывок удалён, дампы на месте"
    assert_eq 600 "$(stat -c %a "$BASE/backups/$own")" "права готового дампа"
    return 0
}

t_migrate_term_during_backup_no_migrate() {
    local m1
    _tm_c0
    m1=$(commit "m1: миграция" "$_TM_MIG")
    STUB_SIGNAL_ON=pg_dump STUB_SIGNAL=TERM STUB_SIGNAL_SLEEP=1 ssh_deploy "$m1 auto"
    # pg_dump доработал, migrate после TERM не начинается: 4 interrupted, inprogress сохранён.
    _tm_expect 4 interrupted
    assert_eq 1 "$(calls_count '^SIGNAL TERM pid=[0-9]+ ')" "TERM отправлен исполнителю"
    assert_eq 0 "$(_tm_applies)" "migrate после TERM"
    [[ -n $(_tm_dumps) ]] || fail "дамп доделан"
    assert_eq backup "$(state_value inprogress step)" "inprogress.step"
    assert_eq "$m1" "$(state_value inprogress sha)"
    assert_link_to "$BASE/current" "$C0"
    return 0
}

# --------------------------------------------------------------------------------------
# rollback — без миграций и без серверной проверки (спека «Исполнитель», шаг 5)
# --------------------------------------------------------------------------------------

t_migrate_rollback_skips_migrations() {
    local c0 m1
    c0=$(commit_c0)
    m1=$(commit "m1: миграция" "$_TM_MIG")
    fake_current "$m1"
    printf '%s\n' "$c0" >>"$BASE/state/deployed"
    ssh_deploy "$c0 rollback"
    _tm_expect 0 rolled-back-to-target
    assert_link_to "$BASE/current" "$c0"
    assert_no_grep "$T/out" '^step=(check-migrations|plan|backup|migrate) '
    assert_eq 0 "$(calls_count 'check_migrations\.py')" "check_migrations.py при откате"
    _tm_no_db
    return 0
}
