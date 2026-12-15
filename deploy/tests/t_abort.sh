#!/usr/bin/env bash
# Тесты режима abort (Задача 13, спека «Исполнитель», шаги 0 и 5, «Провал», «Сигналы»): разбор
# мёртвого state/inprogress прерванного выката (auto, bootstrap) или отката (rollback), в том
# числе прерванного самого abort (поля aborting_*). Исполнитель — настоящий (commit_c0 копирует
# рабочий deploy/), current — через --bootstrap (install_current).
# Раннер: bash deploy/tests/test_deploy.sh abort_

# --------------------------------------------------------------------------------------
# Помощники (префикс _ta_)
# --------------------------------------------------------------------------------------

_ta_log() {
    printf '%s\n' "$BASE/shared/logs/deploy.log"
}

# _ta_expect CODE WORD [ОПИСАНИЕ] — код и итоговая строка последнего запуска обёртки.
_ta_expect() {
    local rc
    rc=$(cat "$T/code")
    [[ $rc == "$1" ]] ||
        fail "код выхода $rc, ожидался $1${3:+ ($3)}; out: $(_short "$T/out"); журнал: $(tail -n 12 "$(_ta_log)" | tr '\n' '|')"
    assert_eq "result=$1 $2" "$(tail -n 1 "$T/out")" "итог${3:+ ($3)}"
    assert_only_status_lines "$T/out"
    assert_eq '' "$(cat "$T/err")" "stderr${3:+ ($3)}"
}

# _ta_c0 — C0 в main и current = C0 (переход через --bootstrap: venv, статика, ссылки).
_ta_c0() {
    C0=$(commit_c0)
    install_current "$C0"
}

# _ta_clean_exit — после итога (не interrupted): inprogress удалён, каталог запуска последнего
# исполнителя удалён, блокировка свободна. (Каталог убитого SIGKILL исполнителя остаётся — его
# чистит housekeeping следующего выката через сутки, спека «Обёртка», шаг 4.)
_ta_clean_exit() {
    local runid
    assert_no_file "$BASE/state/inprogress"
    runid=$(sed -n 's/^systemd-run .*--unit=cargointer-deploy-\([0-9]\{14\}-[0-9a-f]\{6\}\) .*/\1/p' \
        "$STUB_DIR/calls.log" | tail -n 1)
    [[ -n $runid ]] || fail "runid последнего запуска не найден в calls.log"
    assert_no_file "$BASE/state/run/$runid"
    flock -n "$BASE/state/lock" true || fail "блокировка state/lock не освобождена"
}

# _ta_tg_last — путь последнего сообщения Telegram.
_ta_tg_last() {
    printf '%s\n' "$STUB_DIR/tg/$(tg_count).txt"
}

# _ta_reset_kills — счётчики сигнальных крючков стабов заново (крючок срабатывает на N-м
# совпадении за весь тест, а тест запускает несколько выкатов).
_ta_reset_kills() {
    rm -f "$STUB_DIR"/.count.hit.*
}

# _ta_line ERE — номер первой строки FILE по ERE (нет — пусто).
_ta_line() {
    grep -En -m 1 -- "$2" "$1" | cut -d: -f1
}

# _ta_restarts_after_kill — число перезапусков (sudo … restart) в calls.log после строки
# «SIGNAL KILL» (её пишет стаб, убивший исполнитель).
_ta_restarts_after_kill() {
    local n
    n=$(_ta_line "$STUB_DIR/calls.log" '^SIGNAL KILL pid=')
    [[ -n $n ]] || fail "в calls.log нет строки SIGNAL KILL: $(_short "$STUB_DIR/calls.log")"
    tail -n "+$((n + 1))" "$STUB_DIR/calls.log" | grep -c '^sudo -n /usr/bin/systemctl restart '
}

# _ta_marker_commit NAME MSG → SHA коммита, где deploy/deploy.sh сразу после load_config пишет в
# журнал «executor-marker NAME» (прежний маркер убирается).
_ta_marker_commit() {
    local f="$T/work/deploy/deploy.sh"
    sed -i -e "/^    log 'executor-marker /d" \
        -e "s/^    load_config\$/    load_config\n    log 'executor-marker $1'/" "$f" ||
        fail "_ta_marker_commit: sed"
    grep -q "^    log 'executor-marker $1'\$" "$f" || fail "_ta_marker_commit: маркер $1 не вставлен"
    commit "$2" "docs/marker-$1.txt=$1"
}

# _ta_kill_after_switch SHA — выкат SHA убит на шаге restart (после переключения ссылок).
_ta_kill_after_switch() {
    _ta_reset_kills
    STUB_SUDO_KILL_ON='restart cargointer-bot' ssh_deploy "$1 auto"
    _ta_expect 4 executor-died "выкат убит после переключения"
    assert_eq restart "$(state_value inprogress step)" "inprogress.step убитого выката"
    assert_link_to "$BASE/current" "$1"
}

# _ta_kill_before_switch SHA — выкат SHA убит на шаге plan (migrate --plan, до переключения).
_ta_kill_before_switch() {
    _ta_reset_kills
    STUB_PY_KILL_ON=migrate ssh_deploy "$1 auto"
    _ta_expect 4 executor-died "выкат убит до переключения"
    assert_eq plan "$(state_value inprogress step)" "inprogress.step убитого выката"
    assert_link_to "$BASE/current" "$C0"
    assert_file "$BASE/releases/$1"
}

readonly _TA_SUDO3='sudo -n /usr/bin/systemctl restart cargointer
sudo -n /usr/bin/systemctl restart cargointer-bot
sudo -n /usr/bin/systemctl restart --no-block cargointer-qcluster'

# --------------------------------------------------------------------------------------
# Прерванный auto
# --------------------------------------------------------------------------------------

t_abort_after_kill_mid_deploy_restores_previous() {
    local s1
    _ta_c0
    s1=$(commit "s1: новая выдача" docs/1.txt=1)
    _ta_kill_before_switch "$s1"
    assert_eq auto "$(state_value inprogress mode)"
    assert_eq "$C0" "$(state_value inprogress previous)"
    # Мёртвый inprogress: следующий auto отказывает.
    ssh_deploy "$s1 auto"
    _ta_expect 4 interrupted "следующий auto"
    assert_file "$BASE/state/inprogress"
    ssh_deploy "$s1 abort"
    _ta_expect 0 aborted
    assert_link_to "$BASE/current" "$C0"
    assert_link_to "$STATIC_LINK" "$C0"
    assert_no_file "$BASE/releases/$s1"
    assert_eq "$C0" "$(cat "$BASE/state/deployed")" "state/deployed"
    assert_grep "$(_ta_log)" "abort: переданный SHA $s1 игнорируется"
    assert_grep "$(_ta_tg_last)" '^✅ '
    _ta_clean_exit
    # После abort выкат снова идёт.
    ssh_deploy "$s1 auto"
    _ta_expect 0 deployed "выкат после abort"
    assert_link_to "$BASE/current" "$s1"
    return 0
}

t_abort_after_kill_after_switch_default_sha() {
    local s1 ok rm
    _ta_c0
    s1=$(commit "s1: новая выдача" docs/1.txt=1)
    _ta_kill_after_switch "$s1"
    : >"$STUB_DIR/calls.log"
    # SHA по умолчанию — голова main, она же уже переключённый current.
    ssh_deploy "$s1 abort"
    _ta_expect 0 aborted
    assert_eq $'step=abort ok\nstep=switch ok\nstep=restart ok\nstep=health ok\nstep=cleanup ok\nresult=0 aborted' \
        "$(cat "$T/out")" "строки статуса"
    assert_link_to "$BASE/current" "$C0"
    assert_link_to "$STATIC_LINK" "$C0"
    assert_eq "releases/$C0" "$(readlink "$BASE/current")" "current"
    assert_eq "$_TA_SUDO3" "$(grep '^sudo ' "$STUB_DIR/calls.log")" "перезапуск"
    assert_no_grep "$STUB_DIR/calls.log" '^DENIED '
    # Релиз нового SHA удалён — после успешной проверки жизни previous.
    assert_no_file "$BASE/releases/$s1"
    ok=$(_ta_line "$(_ta_log)" "проверка жизни ${C0:0:7}: пройдена")
    rm=$(_ta_line "$(_ta_log)" "abort: удаляется релиз $s1")
    [[ -n $ok && -n $rm ]] || fail "в журнале нет проверки жизни («$ok») или удаления релиза («$rm»)"
    ((ok < rm)) || fail "релиз удалён (строка $rm) до проверки жизни (строка $ok)"
    assert_eq "$C0" "$(cat "$BASE/state/deployed")" "state/deployed"
    assert_eq 0 "$(calls_count 'qcluster-check')" "отложенной проверки qcluster нет"
    assert_grep "$(_ta_tg_last)" '^✅ '
    assert_grep "$(_ta_tg_last)" '^откатываются:$'
    assert_grep "$(_ta_tg_last)" '^• s1: новая выдача$'
    _ta_clean_exit
    return 0
}

t_abort_killed_inside_auto_rollback_restarts() {
    local s1
    _ta_c0
    s1=$(commit "s1: сломанный релиз" docs/1.txt=1)
    # Проверка жизни нового релиза проваливается (устаревшая revision) → автооткат; исполнитель
    # убит при первом перезапуске ОТКАТА — ссылки уже возвращены, процессы ещё на новом релизе.
    STUB_HEALTH_STALE=$s1 STUB_SUDO_KILL_ON='restart cargointer$' STUB_SUDO_KILL_NTH=2 ssh_deploy "$s1 auto"
    _ta_expect 4 executor-died "убит внутри автоотката"
    assert_eq rollback "$(state_value inprogress step)" "inprogress.step"
    assert_link_to "$BASE/current" "$C0"
    assert_eq 0 "$(_ta_restarts_after_kill)" "до abort перезапусков после убийства нет"
    # Решение — по inprogress.step, а не по readlink current: перезапуск всё равно нужен.
    ssh_deploy "$s1 abort"
    _ta_expect 0 aborted
    assert_eq 3 "$(_ta_restarts_after_kill)" "перезапуски abort"
    assert_no_grep "$STUB_DIR/calls.log" '^DENIED '
    assert_grep "$(_ta_log)" "проверка жизни ${C0:0:7}: пройдена"
    assert_link_to "$BASE/current" "$C0"
    assert_link_to "$STATIC_LINK" "$C0"
    assert_no_file "$BASE/releases/$s1"
    _ta_clean_exit
    return 0
}

t_abort_killed_before_switch_no_restart() {
    local s1
    _ta_c0
    s1=$(commit "s1" docs/1.txt=1)
    _ta_kill_before_switch "$s1"
    : >"$STUB_DIR/calls.log"
    ssh_deploy "$s1 abort"
    _ta_expect 0 aborted
    assert_eq $'step=abort ok\nstep=cleanup ok\nresult=0 aborted' "$(cat "$T/out")" "строки статуса"
    assert_eq 0 "$(calls_count '^sudo ')" "sudo"
    assert_eq 0 "$(calls_count '^curl .*/healthz/')" "проверка жизни"
    assert_no_file "$BASE/releases/$s1"
    assert_link_to "$BASE/current" "$C0"
    assert_link_to "$STATIC_LINK" "$C0"
    assert_file "$BASE/releases/$C0/REVISION"
    _ta_clean_exit
    return 0
}

# --------------------------------------------------------------------------------------
# Нечего отменять
# --------------------------------------------------------------------------------------

t_abort_nothing_to_abort_exit0() {
    local s1
    _ta_c0
    s1=$(commit "s1" docs/1.txt=1)
    ssh_deploy "$s1 abort"
    _ta_expect 0 nothing-to-abort
    assert_eq $'step=abort ok\nresult=0 nothing-to-abort' "$(cat "$T/out")" "строки статуса"
    assert_eq 0 "$(calls_count '^(sudo|df|pg_dump|venv-python) ')" "ничего не делалось"
    assert_link_to "$BASE/current" "$C0"
    assert_no_file "$BASE/releases/$s1"
    assert_grep "$(_ta_log)" "abort: переданный SHA $s1 игнорируется"
    _ta_clean_exit
    return 0
}

# --------------------------------------------------------------------------------------
# Прерванный rollback
# --------------------------------------------------------------------------------------

t_abort_interrupted_rollback_completes_to_target() {
    local s1
    _ta_c0
    s1=$(commit "s1: сломанная выдача" docs/1.txt=1)
    ssh_deploy "$s1 auto"
    _ta_expect 0 deployed "выкат s1"
    # rollback убит после сборки: шаг switch записан, ссылки ещё на s1.
    _ta_reset_kills
    STUB_SIGNAL_ON='systemctl:show -p NRestarts' ssh_deploy "$C0 rollback"
    _ta_expect 4 executor-died "rollback убит после сборки"
    assert_eq 'step=build ok' "$(grep '^step=build' "$T/out")" "сборка rollback"
    assert_eq rollback "$(state_value inprogress mode)"
    assert_eq switch "$(state_value inprogress step)"
    assert_link_to "$BASE/current" "$s1"
    : >"$STUB_DIR/calls.log"
    printf 'UNIMPORTABLE myprofile.tasks.new_report\nпрочий вывод\nUNIMPORTABLE x.gone\n' >"$STUB_DIR/shell.default"
    # Прерванный rollback доводится до своей цели.
    ssh_deploy "$s1 abort"
    _ta_expect 0 aborted
    assert_eq $'step=abort ok\nstep=build ok\nstep=switch ok\nstep=restart ok\nstep=health ok\nresult=0 aborted' \
        "$(cat "$T/out")" "строки статуса"
    # Расписания после отката (спека): проверка импорта в целевом релизе, список — в сообщении.
    assert_eq 1 "$(calls_count "^venv-python DSM=cargo\\.settings cwd=$BASE/releases/$C0 $BASE/releases/$C0/manage\\.py shell -c ")" \
        "shell -c в целевом релизе"
    assert_grep "$(_ta_tg_last)" 'расписания на отсутствующие функции: myprofile\.tasks\.new_report, x\.gone; не удалены'
    assert_no_grep "$(_ta_tg_last)" 'прочий вывод'
    assert_link_to "$BASE/current" "$C0"
    assert_link_to "$STATIC_LINK" "$C0"
    assert_eq "$_TA_SUDO3" "$(grep '^sudo ' "$STUB_DIR/calls.log")" "перезапуск"
    assert_grep "$(_ta_log)" "проверка жизни ${C0:0:7}: пройдена"
    assert_eq 0 "$(calls_count 'manage\.py migrate')" "миграций нет"
    assert_eq "$C0"$'\n'"$s1" "$(cat "$BASE/state/deployed")" "state/deployed"
    _ta_clean_exit
    return 0
}

# --------------------------------------------------------------------------------------
# Провал проверки жизни
# --------------------------------------------------------------------------------------

t_abort_health_fail_exit4() {
    local s1
    _ta_c0
    s1=$(commit "s1" docs/1.txt=1)
    _ta_kill_after_switch "$s1"
    : >"$STUB_DIR/calls.log"
    STUB_HEALTH_DOWN=1 ssh_deploy "$s1 abort"
    _ta_expect 4 critical
    assert_eq $'step=abort ok\nstep=switch ok\nstep=restart ok\nstep=health fail\nresult=4 critical' \
        "$(cat "$T/out")" "строки статуса"
    # Без повторов: одно переключение и одни перезапуски; дальше ничего не делается.
    assert_eq "$_TA_SUDO3" "$(grep '^sudo ' "$STUB_DIR/calls.log")" "перезапуск"
    assert_link_to "$BASE/current" "$C0"
    assert_file "$BASE/releases/$s1/REVISION"
    assert_no_grep "$(_ta_log)" "abort: удаляется релиз"
    assert_grep "$(_ta_tg_last)" '^🛑 КРИТИЧНО'
    assert_grep "$(_ta_tg_last)" 'SETUP\.txt, «Ручное восстановление»'
    _ta_clean_exit
    return 0
}

# --------------------------------------------------------------------------------------
# Исполнитель abort
# --------------------------------------------------------------------------------------

t_abort_uses_executor_from_inprogress() {
    local x y
    _ta_c0
    x=$(_ta_marker_commit X "x: исполнитель X")
    _ta_kill_before_switch "$x"
    assert_eq "$x" "$(state_value inprogress executor_sha)" "inprogress.executor_sha"
    y=$(_ta_marker_commit Y "y: исполнитель Y")
    : >"$(_ta_log)"
    ssh_deploy "$y abort"
    _ta_expect 0 aborted "abort прерванного auto"
    assert_grep "$(_ta_log)" "deploy\\[[0-9a-f-]+\\]: executor-marker X\$"
    assert_no_grep "$(_ta_log)" 'executor-marker Y'
    assert_link_to "$BASE/current" "$C0"

    # Прерванный rollback: исполнитель — новый (из current до отката), а не старый целевой.
    ssh_deploy "$x auto"
    _ta_expect 0 deployed "выкат X"
    ssh_deploy "$y auto"
    _ta_expect 0 deployed "выкат Y"
    _ta_reset_kills
    STUB_SIGNAL_ON='systemctl:show -p NRestarts' ssh_deploy "$x rollback"
    _ta_expect 4 executor-died "rollback убит"
    assert_eq rollback "$(state_value inprogress mode)"
    assert_eq "$y" "$(state_value inprogress executor_sha)" "исполнитель rollback"
    : >"$(_ta_log)"
    ssh_deploy "$x abort"
    _ta_expect 0 aborted "abort прерванного rollback"
    assert_grep "$(_ta_log)" "deploy\\[[0-9a-f-]+\\]: executor-marker Y\$"
    assert_no_grep "$(_ta_log)" 'executor-marker X'
    assert_link_to "$BASE/current" "$x"
    _ta_clean_exit
    return 0
}

# --------------------------------------------------------------------------------------
# Грязное дерево и прерванный abort
# --------------------------------------------------------------------------------------

t_abort_dirty_tree_not_refused() {
    local s1
    _ta_c0
    s1=$(commit "s1" docs/1.txt=1)
    _ta_kill_after_switch "$s1"
    printf '# правка на сервере\n' >>"$BASE/current/manage.py"
    ssh_deploy "$s1 abort"
    _ta_expect 0 aborted
    assert_link_to "$BASE/current" "$C0"
    assert_grep "$(_ta_tg_last)" 'предупреждение: в current изменены файлы'
    assert_grep "$(_ta_tg_last)" 'M manage\.py'
    _ta_clean_exit
    return 0
}

t_abort_of_interrupted_abort() {
    local s1
    _ta_c0
    s1=$(commit "s1" docs/1.txt=1)
    _ta_kill_after_switch "$s1"
    # abort убит после switch_links (на первом перезапуске): ссылки уже на previous.
    _ta_reset_kills
    STUB_SUDO_KILL_ON='restart cargointer$' ssh_deploy "$C0 abort"
    _ta_expect 4 executor-died "abort убит"
    assert_link_to "$BASE/current" "$C0"
    assert_eq abort "$(state_value inprogress mode)" "inprogress.mode"
    assert_eq restart "$(state_value inprogress step)" "inprogress.step"
    assert_eq auto "$(state_value inprogress aborting_mode)" "aborting_mode"
    assert_eq "$s1" "$(state_value inprogress aborting_sha)" "aborting_sha"
    assert_eq "$C0" "$(state_value inprogress aborting_previous)" "aborting_previous"
    assert_eq restart "$(state_value inprogress aborting_step)" "aborting_step"
    assert_eq "$s1" "$(state_value inprogress executor_sha)" "executor_sha"
    assert_file "$BASE/releases/$s1"
    # Повторный abort продолжает то же восстановление по aborting_*.
    : >"$STUB_DIR/calls.log"
    ssh_deploy "$s1 abort"
    _ta_expect 0 aborted "повторный abort"
    assert_eq "$_TA_SUDO3" "$(grep '^sudo ' "$STUB_DIR/calls.log")" "перезапуск"
    assert_grep "$(_ta_log)" "проверка жизни ${C0:0:7}: пройдена"
    assert_link_to "$BASE/current" "$C0"
    assert_link_to "$STATIC_LINK" "$C0"
    assert_no_file "$BASE/releases/$s1"
    assert_eq "$C0" "$(cat "$BASE/state/deployed")" "state/deployed"
    _ta_clean_exit
    return 0
}
