#!/usr/bin/env bash
# Тесты обёртки deploy/cargointer-deploy (Задача 7): SSH-режим, блокировка, выбор и запуск
# исполнителя, опрос статуса, --post-check, --notify. Исполнитель — fake-executor.sh.
# Раннер: bash deploy/tests/test_deploy.sh 'wrapper|notify'

# --------------------------------------------------------------------------------------
# Помощники (префикс _tw_)
# --------------------------------------------------------------------------------------

_tw_log() {
    printf '%s\n' "$BASE/shared/logs/deploy.log"
}

# _tw_last_runid — runid последнего запуска исполнителя (из вызова стаба systemd-run).
_tw_last_runid() {
    sed -n 's/^systemd-run .*--unit=cargointer-deploy-\([0-9]\{14\}-[0-9a-f]\{6\}\) .*/\1/p' \
        "$STUB_DIR/calls.log" | tail -n 1
}

# _tw_set_current SHA — ссылка current → releases/SHA (каталог-заглушка, без --bootstrap).
_tw_set_current() {
    mkdir -p "$BASE/releases/$1" || fail "mkdir releases/$1"
    ln -sfn "releases/$1" "$BASE/current" || fail "ссылка current"
}

# _tw_fetch — repo.git видит текущую голову origin (как после прошлого выката).
_tw_fetch() {
    _q git -C "$BASE/repo.git" fetch -q origin '+refs/heads/main:refs/remotes/origin/main'
}

_tw_lock_busy() {
    ! flock -n "$BASE/state/lock" true
}

# _tw_hold_lock [SECONDS] — держать state/lock фоновым процессом flock (pid — TW_HOLDER; -o:
# блокировку держит только flock, не sleep). Остатки убивает уборка мира.
_tw_hold_lock() {
    flock -o "$BASE/state/lock" sleep "${1:-60}" &
    TW_HOLDER=$!
    wait_until 5 _tw_lock_busy || fail "фоновый процесс не взял блокировку"
}

_tw_release_lock() {
    kill "$TW_HOLDER" 2>/dev/null
    wait_until 5 flock -n "$BASE/state/lock" true || fail "блокировка не освободилась"
}

# _tw_three — fake-исполнитель и три коммита main: C0 S1 S2 (глобальные).
_tw_three() {
    use_fake_executor
    C0=$(commit_c0)
    S1=$(commit "s1" docs/1.txt=1)
    S2=$(commit "s2" docs/2.txt=2)
}

# _tw_inprogress SHA STEP EXECUTOR_SHA [PID] — state/inprogress «мёртвого» выката.
_tw_inprogress() {
    printf 'pid=%s\nsha=%s\nprevious=\nmode=auto\nstep=%s\nexecutor_sha=%s\nrunid=20260101000000-aaaaaa\n' \
        "${4:-999999}" "$1" "$2" "$3" >"$BASE/state/inprogress"
}

# _tw_prepared SHA EXECUTOR_SHA — state/prepared.
_tw_prepared() {
    printf 'sha=%s\nprevious=\nstop=0\nexecutor_sha=%s\n' "$1" "$2" >"$BASE/state/prepared"
}

# _tw_executor_was SHA — последний запуск выполнил deploy/ из коммита SHA.
_tw_executor_was() {
    local id line
    id=$(fake_id_of "$1") || fail "нет fake-id в $1"
    line=$(grep '^fake-executor ' "$STUB_DIR/calls.log" | tail -n 1)
    [[ $line == "fake-executor id=$id "* ]] ||
        fail "исполнитель не из $1 (ожидалась метка $id): «$line»"
    return 0
}

# _tw_notify TEXT — `cargointer-deploy --notify` с текстом на stdin; код — возвращается.
_tw_notify() {
    local rc=0
    printf '%s' "$1" | bash "$WRAPPER" --notify >"$T/out" 2>"$T/err" || rc=$?
    return "$rc"
}

_tw_tg_text() {
    cat "$STUB_DIR/tg/$1.txt"
}

_tw_no_launch() {
    assert_eq 0 "$(calls_count '^systemd-run ')" "исполнитель не должен запускаться${1:+ ($1)}"
}

# --------------------------------------------------------------------------------------
# Разбор команды
# --------------------------------------------------------------------------------------

t_wrapper_rejects_garbage() {
    local c0 bad
    use_fake_executor
    c0=$(commit_c0)
    _tw_fetch
    for bad in "x; echo" "${c0^^} auto" "${c0:0:39} auto" "${c0}0 auto" "$c0 deploy" \
        "$c0 auto extra" "$c0  auto" " $c0 auto" "$c0 auto;id" "$c0"$'\n'"auto" "$c0 auto"$'\n' \
        "$c0 AUTO" "$c0" "" "--boot-check"; do
        ssh_deploy "$bad"
        assert_code 2 "«$bad»"
        assert_eq 'result=2 bad-args' "$(cat "$T/out")" "«$bad»"
        assert_eq '' "$(cat "$T/err")" "stderr «$bad»"
    done
    _tw_no_launch
    assert_eq 0 "$(tg_count)" "Telegram на мусор"
    # По SSH аргументы командной строки игнорируются: решает только SSH_ORIGINAL_COMMAND.
    SSH_CONNECTION='1.2.3.4 1 5.6.7.8 22' SSH_ORIGINAL_COMMAND='junk' \
        bash "$WRAPPER" "$c0" auto </dev/null >"$T/out" 2>"$T/err"
    assert_code 2 "аргументы при SSH"
    assert_eq 'result=2 bad-args' "$(cat "$T/out")"
    _tw_no_launch
    assert_grep "$(_tw_log)" 'bad-args'
    return 0
}

t_wrapper_ssh_cannot_use_local_modes() {
    local c0 m
    use_fake_executor
    c0=$(commit_c0)
    for m in --boot-check "--bootstrap $c0" "--post-check 20261215000000-abcdef" --notify \
        "--qcluster-check 20261215000000-abcdef"; do
        ssh_deploy "$m"
        assert_code 2 "по SSH «$m»"
        assert_eq 'result=2 bad-args' "$(cat "$T/out")" "по SSH «$m»"
    done
    assert_no_file "$BASE/state/status.20261215000000-abcdef"
    assert_eq 0 "$(tg_count)"
    _tw_no_launch
    return 0
}

# --------------------------------------------------------------------------------------
# Проверка SHA
# --------------------------------------------------------------------------------------

t_wrapper_rejects_sha_not_in_main() {
    local side m
    use_fake_executor
    commit_c0 >/dev/null
    side=$(commit_side other "только в ветке" docs/side.txt=1)
    # Объект в repo.git есть, но не в origin/main.
    _q git -C "$BASE/repo.git" fetch -q origin '+refs/heads/other:refs/heads/other'
    for m in auto rollback abort finish prepare; do
        ssh_deploy "$side $m"
        assert_code 2 "не из main, $m"
        assert_eq 'result=2 refused' "$(cat "$T/out")" "$m"
    done
    assert_grep "$(_tw_log)" "$side не входит в origin/main"
    _tw_no_launch
    return 0
}

t_wrapper_rejects_unsupported_sha() {
    local u n m
    use_fake_executor
    commit_c0 >/dev/null
    u=$(commit_unsupported)
    ssh_deploy "$u auto"
    assert_code 2 "без deploy/deploy.sh"
    assert_eq 'result=2 refused' "$(cat "$T/out")"
    assert_grep "$(_tw_log)" "коммит $u не поддерживается \\(нет deploy/deploy.sh\\)"
    n=$(commit "без constraints" constraints.txt=@del)
    ssh_deploy "$n rollback"
    assert_code 2 "без constraints.txt"
    assert_grep "$(_tw_log)" "коммит $n не поддерживается \\(нет constraints.txt\\)"
    m=$(commit "без 0001" constraints.txt=x myprofile/migrations/0001_initial.py=@del)
    ssh_deploy "$m abort"
    assert_code 2 "без 0001_initial"
    assert_grep "$(_tw_log)" "коммит $m не поддерживается \\(нет myprofile/migrations/0001_initial.py\\)"
    _tw_no_launch
    return 0
}

t_wrapper_rejects_unknown_object() {
    local ghost=0123456789abcdef0123456789abcdef01234567
    use_fake_executor
    commit_c0 >/dev/null
    ssh_deploy "$ghost auto"
    assert_code 2 "неизвестный объект"
    assert_eq 'result=2 refused' "$(cat "$T/out")"
    assert_grep "$(_tw_log)" "коммита $ghost нет в repo.git"
    ssh_deploy "$ghost abort"
    assert_code 2 "неизвестный объект, abort"
    _tw_no_launch
    return 0
}

t_wrapper_fetch_updates_origin_main() {
    local s1
    use_fake_executor
    commit_c0 >/dev/null
    s1=$(commit "голова" docs/a.txt=1)
    git -C "$BASE/repo.git" rev-parse -q --verify refs/remotes/origin/main >/dev/null &&
        fail "до запуска repo.git не должен знать origin/main"
    ssh_deploy "$s1 auto"
    assert_code 0 "выкат головы, которой ещё нет в repo.git"
    assert_eq "$(git -C "$T/origin.git" rev-parse refs/heads/main)" \
        "$(git -C "$BASE/repo.git" rev-parse refs/remotes/origin/main)" "origin/main после fetch"
    return 0
}

# --------------------------------------------------------------------------------------
# Блокировка и прерванный выкат
# --------------------------------------------------------------------------------------

t_wrapper_busy_lock_non_auto() {
    local c0 m t0
    use_fake_executor
    c0=$(commit_c0)
    conf_set LOCK_WAIT_SECONDS 30
    _tw_hold_lock
    for m in rollback abort prepare finish; do
        t0=$SECONDS
        ssh_deploy "$c0 $m"
        assert_code 2 "занято, $m"
        assert_eq 'result=2 busy' "$(cat "$T/out")" "$m"
        ((SECONDS - t0 < 5)) || fail "$m ждал блокировку $((SECONDS - t0)) с"
    done
    assert_eq 0 "$(tg_count)" "Telegram для не-auto"
    _tw_no_launch
    return 0
}

t_wrapper_auto_waits_then_busy_and_telegram() {
    local c0 t0
    use_fake_executor
    c0=$(commit_c0)
    _tw_hold_lock
    t0=$SECONDS
    ssh_deploy "$c0 auto"
    assert_code 2 "auto после ожидания"
    assert_eq 'result=2 busy' "$(cat "$T/out")"
    ((SECONDS - t0 >= 2)) || fail "auto не ждал LOCK_WAIT_SECONDS (прошло $((SECONDS - t0)) с)"
    assert_eq 1 "$(tg_count)"
    assert_eq "выкат ${c0:0:7} не начат: идёт другой выкат" "$(_tw_tg_text 1)"
    _tw_no_launch

    # Блокировку отпустили во время ожидания — auto выкатывает.
    conf_set LOCK_WAIT_SECONDS 20
    _tw_release_lock
    _tw_hold_lock 1
    ssh_deploy "$c0 auto"
    assert_code 0 "auto дождался блокировки"
    assert_eq 'result=0 deployed' "$(tail -n 1 "$T/out")"
    assert_eq 1 "$(tg_count)" "лишний Telegram"
    return 0
}

t_wrapper_dead_inprogress_foreign_pid_is_interrupted() {
    local m
    _tw_three
    # pid в inprogress принадлежит живому чужому процессу (сам тест), блокировка свободна.
    _tw_inprogress "$S1" migrate "$C0" "$$"
    ssh_deploy "$S2 auto"
    assert_code 4 "прерванный выкат"
    assert_eq 'result=4 interrupted' "$(cat "$T/out")"
    assert_eq 1 "$(tg_count)"
    assert_eq "прерванный выкат $S1 на шаге migrate; выполните Run workflow с mode=abort (sha не важен)" \
        "$(_tw_tg_text 1)"
    for m in rollback prepare finish; do
        ssh_deploy "$S1 $m"
        assert_code 4 "прерванный выкат, $m"
    done
    _tw_no_launch "прерванный"

    # Обрезанный inprogress — всё равно «прерван».
    printf 'pid=12' >"$BASE/state/inprogress"
    ssh_deploy "$S2 auto"
    assert_code 4 "обрезанный inprogress"
    assert_eq 'result=4 interrupted' "$(cat "$T/out")"
    _tw_no_launch "обрезанный"

    # abort как раз это и разбирает: запуск идёт.
    _tw_inprogress "$S1" migrate "$C0" "$$"
    STUB_FAKE_RESULT='0 aborted' ssh_deploy "$S2 abort"
    assert_code 0 "abort при прерванном выкате"
    assert_eq 'result=0 aborted' "$(tail -n 1 "$T/out")"
    _tw_executor_was "$C0"
    return 0
}

# --------------------------------------------------------------------------------------
# Вывод и опрос
# --------------------------------------------------------------------------------------

t_wrapper_status_lines_only() {
    local c0
    use_fake_executor
    c0=$(commit_c0)
    STUB_FAKE_STEPS='step=fetch ok;мусор /etc/passwd;step=build ok;  step=x ok;STEP=y ok;step=a ok extra;step=check-migrations skip' \
        ssh_deploy "$c0 auto"
    assert_code 0 "успешный запуск"
    assert_only_status_lines "$T/out"
    assert_only_status_lines "$T/err"
    assert_eq '' "$(cat "$T/err")" "stderr успешного запуска"
    assert_eq $'step=fetch ok\nstep=build ok\nstep=check-migrations skip\nresult=0 deployed' "$(cat "$T/out")"

    STUB_FAKE_STEPS='step=fetch ok;fatal: git сломался;step=build fail' STUB_FAKE_RESULT='3 not-deployed' \
        ssh_deploy "$c0 auto"
    assert_code 3 "неуспешный запуск"
    assert_only_status_lines "$T/out"
    assert_eq '' "$(cat "$T/err")" "stderr неуспешного запуска"
    assert_eq $'step=fetch ok\nstep=build fail\nresult=3 not-deployed' "$(cat "$T/out")"

    ssh_deploy "0123456789abcdef0123456789abcdef01234567 auto"
    assert_code 2
    assert_only_status_lines "$T/out"
    assert_eq '' "$(cat "$T/err")" "stderr отказа"
    # Подробности — только в журнале.
    assert_grep "$(_tw_log)" 'нет в repo\.git'
    assert_grep "$(_tw_log)" 'origin/main'
    return 0
}

t_wrapper_old_result_not_accepted() {
    local c0
    use_fake_executor
    c0=$(commit_c0)
    printf 'step=fetch ok\nresult=0 deployed\n' >"$BASE/state/status.20200101000000-abcdef"
    STUB_FAKE_RESULT=3 ssh_deploy "$c0 auto"
    assert_code 3 "итог чужого запуска не принят"
    assert_eq 'result=3 not-deployed' "$(cat "$T/out")"
    return 0
}

t_wrapper_launch_failed() {
    local c0
    use_fake_executor
    c0=$(commit_c0)
    STUB_SYSTEMD_RUN_FAIL=1 ssh_deploy "$c0 auto"
    assert_code 3 "сбой systemd-run"
    assert_eq 'result=3 launch-failed' "$(cat "$T/out")"
    assert_eq '' "$(cat "$T/err")"
    return 0
}

t_wrapper_unexpected_error_still_reports_result() {
    local c0
    use_fake_executor
    c0=$(commit_c0)
    # state/lock — каталог: открыть блокировку нельзя, обёртка падает до запуска исполнителя.
    mkdir "$BASE/state/lock"
    ssh_deploy "$c0 rollback"
    assert_code 3 "непредвиденная ошибка до запуска"
    assert_eq 'result=3 launch-failed' "$(cat "$T/out")"
    assert_eq '' "$(cat "$T/err")"
    _tw_no_launch
    assert_grep "$(_tw_log)" 'непредвиденный выход обёртки'
    return 0
}

t_wrapper_launches_via_bash() {
    local c0 s1 runid line u
    use_fake_executor
    c0=$(commit_c0)
    chmod -x "$T/work/deploy/deploy.sh"
    s1=$(commit "deploy.sh без бита исполнения")
    assert_eq 100644 "$(git -C "$T/work" ls-tree "$s1" deploy/deploy.sh | cut -d' ' -f1)" "режим deploy.sh в коммите"
    ssh_deploy "$s1 auto"
    assert_code 0 "исполнитель без бита исполнения"
    assert_eq 'result=0 deployed' "$(cat "$T/out")"
    runid=$(_tw_last_runid)
    [[ -n $runid ]] || fail "нет вызова systemd-run с --unit=cargointer-deploy-<runid>: $(calls)"
    u="cargointer-deploy-$runid"
    line=$(grep '^systemd-run ' "$STUB_DIR/calls.log")
    [[ $line == *" --user --collect --unit=$u "* ]] || fail "нет --user --collect --unit: $line"
    [[ $line == *" /bin/bash $BASE/state/run/$runid/deploy/deploy.sh $runid $s1 auto" ]] ||
        fail "исполнитель не через /bin/bash с абсолютным путём: $line"
    [[ $line == *" --setenv=CARGOINTER_DEPLOY_CONF=$CARGOINTER_DEPLOY_CONF "* ]] || fail "нет --setenv конфига: $line"
    assert_grep "$STUB_DIR/units/$u.props" "^ExecStopPost=/bin/bash $WRAPPER --post-check $runid\$"
    assert_grep "$STUB_DIR/units/$u.props" '^Nice=10$'
    assert_grep "$STUB_DIR/units/$u.props" '^IOSchedulingClass=idle$'
    assert_grep "$STUB_DIR/units/$u.props" '^KillMode=mixed$'
    assert_no_grep "$STUB_DIR/units/$u.props" '^MemoryHigh='
    _tw_executor_was "$s1"

    # MEMORY_HIGH из конфига — свойством юнита.
    conf_set MEMORY_HIGH 512M
    ssh_deploy "$s1 auto"
    assert_code 0
    assert_grep "$STUB_DIR/units/cargointer-deploy-$(_tw_last_runid).props" '^MemoryHigh=512M$'
    return 0
}

t_wrapper_run_dir_removed_by_executor() {
    local c0 runid
    use_fake_executor
    c0=$(commit_c0)
    ssh_deploy "$c0 auto"
    assert_code 0
    runid=$(_tw_last_runid)
    wait_until 10 unit_is "cargointer-deploy-$runid" inactive || fail "юнит не завершился"
    assert_no_file "$BASE/state/run/$runid"
    assert_file "$BASE/state/status.$runid"
    return 0
}

t_wrapper_run_dir_has_deploy_and_args() {
    local s1 runid rd
    _tw_three
    _tw_set_current "$S2"
    s1=$S1
    STUB_FAKE_SLEEP=30 STUB_FAKE_STEPS='step=fetch ok' ssh_deploy "$s1 rollback" &
    wait_until 10 grep -q '^runid=' "$BASE/state/inprogress" 2>/dev/null || fail "исполнитель не стартовал"
    runid=$(state_value inprogress runid)
    rd="$BASE/state/run/$runid"
    assert_file "$rd/deploy/deploy.sh"
    assert_file "$rd/deploy/fake-id"
    assert_eq "$(fake_id_of "$S2")" "$(cat "$rd/deploy/fake-id")" "deploy/ — из коммита исполнителя"
    assert_grep "$rd/args" "^sha=$s1\$"
    assert_grep "$rd/args" '^mode=rollback$'
    assert_grep "$rd/args" "^executor_sha=$S2\$"
    assert_eq "$S2" "$(state_value inprogress executor_sha)" "inprogress.executor_sha у исполнителя"
    return 0
}

t_wrapper_launch_race_busy_not_died() {
    local c0 i rc1 rc2 p1 p2 f u
    use_fake_executor
    c0=$(commit_c0)
    _tw_fetch
    DEPLOY_OUT=$T/out1 DEPLOY_ERR=$T/err1 STUB_FAKE_SLEEP=2 ssh_deploy "$c0 rollback" &
    p1=$!
    DEPLOY_OUT=$T/out2 DEPLOY_ERR=$T/err2 STUB_FAKE_SLEEP=2 ssh_deploy "$c0 rollback" &
    p2=$!
    wait "$p1"
    rc1=$?
    wait "$p2"
    rc2=$?
    for f in "$STUB_DIR"/units/cargointer-deploy-*; do
        [[ $f == *.* ]] && continue
        u=${f##*/}
        wait_until 10 unit_is "$u" inactive || fail "юнит $u не завершился"
    done
    case "$rc1 $rc2" in
        '0 2')
            assert_eq 'result=0 deployed' "$(tail -n 1 "$T/out1")"
            assert_eq 'result=2 busy' "$(tail -n 1 "$T/out2")"
            ;;
        '2 0')
            assert_eq 'result=2 busy' "$(tail -n 1 "$T/out1")"
            assert_eq 'result=0 deployed' "$(tail -n 1 "$T/out2")"
            ;;
        *) fail "коды гонки: $rc1 $rc2; out1: $(_short "$T/out1"); out2: $(_short "$T/out2")" ;;
    esac
    for i in 1 2; do
        assert_only_status_lines "$T/out$i"
        assert_eq '' "$(cat "$T/err$i")"
    done
    for f in "$BASE"/state/status.*; do
        assert_no_grep "$f" 'executor-died'
    done
    return 0
}

# --------------------------------------------------------------------------------------
# --post-check
# --------------------------------------------------------------------------------------

t_wrapper_post_check_marks_executor_died() {
    local c0 s1 bg rc runid pid
    use_fake_executor
    c0=$(commit_c0)
    s1=$(commit "s1" docs/1.txt=1)
    STUB_FAKE_SLEEP=60 STUB_FAKE_STEPS='step=fetch ok;step=build ok' ssh_deploy "$c0 auto" &
    bg=$!
    wait_until 10 grep -q '^step=build$' "$BASE/state/inprogress" 2>/dev/null || fail "исполнитель не дошёл до build"
    pid=$(state_value inprogress pid)
    runid=$(state_value inprogress runid)
    kill -9 "$pid"
    wait "$bg"
    rc=$?
    assert_eq 4 "$rc" "код обёртки при гибели исполнителя"
    assert_eq $'step=fetch ok\nstep=build ok\nresult=4 executor-died' "$(cat "$T/out")"
    assert_eq '' "$(cat "$T/err")"
    assert_grep "$BASE/state/status.$runid" '^result=4 executor-died$'
    assert_eq 1 "$(grep -c '^result=' "$BASE/state/status.$runid")" "итог один"
    wait_until 5 test "$(tg_count)" = 1 || fail "нет сообщения о гибели"
    assert_eq "🛑 выкат $c0 прерван на шаге build; выполните abort" "$(head -n 1 "$STUB_DIR/tg/1.txt")"
    assert_file "$BASE/state/run/$runid/deploy/deploy.sh"
    assert_file "$BASE/state/inprogress"

    ssh_deploy "$s1 auto"
    assert_code 4 "следующий auto после гибели"
    assert_eq 'result=4 interrupted' "$(cat "$T/out")"
    return 0
}

t_wrapper_post_check_after_wrapper_gone() {
    local c0 wpid runid pid
    use_fake_executor
    c0=$(commit_c0)
    SSH_CONNECTION='1.2.3.4 1 5.6.7.8 22' SSH_ORIGINAL_COMMAND="$c0 auto" STUB_FAKE_SLEEP=60 \
        STUB_FAKE_STEPS='step=fetch ok' bash "$WRAPPER" </dev/null >"$T/out" 2>"$T/err" &
    wpid=$!
    wait_until 10 grep -q '^runid=' "$BASE/state/inprogress" 2>/dev/null || fail "исполнитель не стартовал"
    runid=$(state_value inprogress runid)
    pid=$(state_value inprogress pid)
    kill "$wpid"
    wait_until 5 pid_dead "$wpid" || fail "обёртка не завершилась"
    pid_alive "$pid" || fail "исполнитель погиб вместе с обёрткой"
    assert_file "$BASE/state/run/$runid/deploy/deploy.sh"
    kill -9 "$pid"
    wait_until 10 grep -q '^result=4 executor-died$' "$BASE/state/status.$runid" ||
        fail "--post-check не дописал executor-died: $(_short "$BASE/state/status.$runid")"
    wait_until 5 test "$(tg_count)" = 1 || fail "нет сообщения о гибели"
    assert_eq "🛑 выкат $c0 прерван на шаге fetch; выполните abort" "$(head -n 1 "$STUB_DIR/tg/1.txt")"
    assert_file "$BASE/state/run/$runid/deploy/deploy.sh"
    assert_file "$BASE/state/run/$runid/args"
    return 0
}

t_wrapper_post_check_noop_on_normal_exit() {
    local c0 runid r
    use_fake_executor
    c0=$(commit_c0)
    for r in '0 deployed' '3 not-deployed'; do
        : >"$(_tw_log)"
        STUB_FAKE_RESULT=$r ssh_deploy "$c0 auto"
        assert_code "${r%% *}"
        runid=$(_tw_last_runid)
        wait_until 10 unit_is "cargointer-deploy-$runid" inactive || fail "юнит не завершился"
        assert_eq "result=$r" "$(cat "$BASE/state/status.$runid")" "status-файл без дописки"
        assert_grep "$(_tw_log)" "--post-check $runid: итог уже записан"
    done
    assert_eq 0 "$(tg_count)" "Telegram от --post-check"
    return 0
}

t_wrapper_post_check_sha_from_args() {
    local runid=20261215000000-abcdef sha=0123456789abcdef0123456789abcdef01234567
    mkdir -p "$BASE/state/run/$runid"
    printf 'sha=%s\nmode=auto\nexecutor_sha=%s\n' "$sha" "$sha" >"$BASE/state/run/$runid/args"
    printf 'step=fetch ok\n' >"$BASE/state/status.$runid"
    SERVICE_RESULT=signal EXIT_CODE=killed EXIT_STATUS=KILL bash "$WRAPPER" --post-check "$runid" \
        </dev/null >"$T/out" 2>"$T/err"
    assert_code 0 "--post-check"
    assert_eq '' "$(cat "$T/out")$(cat "$T/err")" "вывод --post-check"
    assert_eq $'step=fetch ok\nresult=4 executor-died' "$(cat "$BASE/state/status.$runid")"
    assert_eq 1 "$(tg_count)"
    [[ $(head -n 1 "$STUB_DIR/tg/1.txt") == "🛑 выкат $sha прерван на шаге "* ]] ||
        fail "текст: $(_tw_tg_text 1)"
    # Повторный вызов и мусорный runid — ничего.
    bash "$WRAPPER" --post-check "$runid" </dev/null >"$T/out" 2>"$T/err"
    assert_code 0
    assert_eq 1 "$(grep -c '^result=' "$BASE/state/status.$runid")"
    bash "$WRAPPER" --post-check '../../etc' </dev/null >"$T/out" 2>"$T/err"
    assert_code 0 "мусорный runid"
    assert_eq 1 "$(tg_count)"
    return 0
}

# --------------------------------------------------------------------------------------
# Выбор исполнителя
# --------------------------------------------------------------------------------------

t_wrapper_abort_executor_from_inprogress() {
    _tw_three
    _tw_set_current "$C0"
    _tw_inprogress "$S2" migrate "$S1"
    _tw_prepared "$S2" "$C0"
    STUB_FAKE_RESULT='0 aborted' ssh_deploy "$S2 abort"
    assert_code 0
    _tw_executor_was "$S1"
    return 0
}

t_wrapper_abort_executor_from_prepared() {
    _tw_three
    _tw_set_current "$C0"
    _tw_prepared "$S2" "$S1"
    STUB_FAKE_RESULT='0 aborted' ssh_deploy "$S2 abort"
    assert_code 0
    _tw_executor_was "$S1"
    # Обрезанный inprogress без executor_sha — следующий источник (prepared).
    printf 'pid=1\nsha=' >"$BASE/state/inprogress"
    STUB_FAKE_RESULT='0 aborted' ssh_deploy "$C0 abort"
    assert_code 0
    _tw_executor_was "$S1"
    return 0
}

t_wrapper_abort_executor_from_current() {
    _tw_three
    _tw_set_current "$S1"
    STUB_FAKE_RESULT='0 nothing-to-abort' ssh_deploy "$S2 abort"
    assert_code 0
    _tw_executor_was "$S1"
    # Нет ни состояния, ни current — исполнитель из переданного SHA.
    rm -f "$BASE/current"
    STUB_FAKE_RESULT='0 nothing-to-abort' ssh_deploy "$S2 abort"
    assert_code 0
    _tw_executor_was "$S2"
    return 0
}

t_wrapper_finish_executor_from_prepared() {
    _tw_three
    _tw_set_current "$C0"
    _tw_prepared "$S2" "$S1"
    STUB_FAKE_RESULT='0 finished' ssh_deploy "$S2 finish"
    assert_code 0
    assert_eq 'result=0 finished' "$(tail -n 1 "$T/out")"
    _tw_executor_was "$S1"
    grep '^fake-executor ' "$STUB_DIR/calls.log" | tail -n 1 | grep -q " sha=$S2 mode=finish\$" ||
        fail "исполнителю не передан sha/mode: $(calls)"
    return 0
}

t_wrapper_finish_without_prepared_refused() {
    _tw_three
    _tw_set_current "$C0"
    ssh_deploy "$S1 finish"
    assert_code 2
    assert_eq 'result=2 refused' "$(cat "$T/out")"
    _tw_no_launch
    return 0
}

t_wrapper_rollback_executor_is_newer() {
    _tw_three
    # Откат назад: исполнитель — из current (новее).
    _tw_set_current "$S2"
    STUB_FAKE_RESULT='0 rolled-back-to-target' ssh_deploy "$S1 rollback"
    assert_code 0
    _tw_executor_was "$S2"
    # Вперёд: исполнитель — из целевого SHA.
    _tw_set_current "$S1"
    ssh_deploy "$S2 auto"
    assert_code 0
    _tw_executor_was "$S2"
    # Нет current — из целевого SHA.
    rm -f "$BASE/current"
    ssh_deploy "$S1 rollback"
    assert_code 0
    _tw_executor_was "$S1"
    return 0
}

# --------------------------------------------------------------------------------------
# Отложенный выкат (спека autofix 5.7)
# --------------------------------------------------------------------------------------

# Сквозной: настоящий исполнитель («занято» на проверке №1) → обёртка → строки статуса, код 2.
t_wrapper_arrival_busy_end_to_end() {
    local g s1
    commit_c0 >/dev/null
    g=$(commit "g: deploy_guard" "ops/management/commands/deploy_guard.py=# deploy_guard (стенд)")
    install_current "$g"
    s1=$(commit "s1" docs/1.txt=1)
    STUB_GUARD_BUSY=1 ssh_deploy "$s1 auto"
    assert_code 2 "arrival-busy"
    assert_only_status_lines "$T/out"
    assert_eq '' "$(cat "$T/err")" "stderr"
    assert_eq $'step=fetch ok\nstep=preflight ok\nstep=direction ok\nstep=hold skip\nresult=2 arrival-busy' \
        "$(cat "$T/out")" "строки статуса"
    assert_grep "$(_tw_log)" 'итог: result=2 arrival-busy'
    return 0
}

# Слова отсрочки с кодами 0/2/3 обёртка пропускает как есть.
t_wrapper_deferred_words_pass_through() {
    local c0 r
    use_fake_executor
    c0=$(commit_c0)
    for r in '0 superseded' '2 arrival-busy' '3 deferred-expired'; do
        STUB_FAKE_STEPS='step=fetch skip' STUB_FAKE_RESULT=$r ssh_deploy "$c0 auto"
        assert_code "${r%% *}" "$r"
        assert_eq $'step=fetch skip\nresult='"$r" "$(cat "$T/out")" "$r"
        assert_eq '' "$(cat "$T/err")" "stderr $r"
    done
    return 0
}

# --------------------------------------------------------------------------------------
# Локальный (аварийный) режим
# --------------------------------------------------------------------------------------

t_wrapper_local_mode_same_checks() {
    local c0 side u
    use_fake_executor
    c0=$(commit_c0)
    side=$(commit_side other "сбоку" docs/side.txt=1)
    u=$(commit_unsupported)
    [[ -z ${SSH_CONNECTION-}${SSH_ORIGINAL_COMMAND-} ]] || fail "в окружении теста есть SSH_*"
    local_deploy "x; echo"
    assert_code 2 "мусор"
    assert_eq 'result=2 bad-args' "$(cat "$T/out")"
    local_deploy "$c0"
    assert_code 2 "один аргумент"
    local_deploy "$c0" auto extra
    assert_code 2 "лишний аргумент"
    local_deploy "${c0^^}" auto
    assert_code 2 "верхний регистр"
    local_deploy "$c0" deploy
    assert_code 2 "неизвестный режим"
    local_deploy --unknown
    assert_code 2 "неизвестный ключ"
    local_deploy
    assert_code 2 "без аргументов"
    assert_eq 'result=2 bad-args' "$(cat "$T/out")"
    local_deploy "$side" auto
    assert_code 2 "не из main"
    assert_eq 'result=2 refused' "$(cat "$T/out")"
    local_deploy "$u" rollback
    assert_code 2 "неподдерживаемый"
    assert_eq 'result=2 refused' "$(cat "$T/out")"
    _tw_no_launch
    local_deploy "$c0" auto
    assert_code 0 "локальный запуск"
    assert_eq 'result=0 deployed' "$(cat "$T/out")"
    assert_eq '' "$(cat "$T/err")"
    return 0
}

t_wrapper_local_offline_uses_cache() {
    local c0
    use_fake_executor
    c0=$(commit_c0)
    _tw_fetch
    mv "$T/origin.git" "$T/origin.gone"
    local_deploy "$c0" auto
    assert_code 0 "локально без GitHub — по кешу"
    assert_eq 'result=0 deployed' "$(cat "$T/out")"
    assert_grep "$(_tw_log)" 'предупреждение: git fetch не удался'
    return 0
}

t_wrapper_ssh_offline_exit3() {
    local c0
    use_fake_executor
    c0=$(commit_c0)
    _tw_fetch
    mv "$T/origin.git" "$T/origin.gone"
    ssh_deploy "$c0 auto"
    assert_code 3 "по SSH без GitHub"
    assert_eq 'result=3 github-unreachable' "$(cat "$T/out")"
    _tw_no_launch
    return 0
}

t_wrapper_sets_xdg_runtime_dir() {
    local c0
    use_fake_executor
    c0=$(commit_c0)
    [[ -z ${XDG_RUNTIME_DIR-} ]] || fail "world_new не убрал XDG_RUNTIME_DIR"
    local_deploy "$c0" auto
    assert_code 0 "локальный запуск с пустым XDG_RUNTIME_DIR"
    assert_grep "$STUB_DIR/calls.log" "^systemd-run XDG_RUNTIME_DIR=/run/user/$(id -u) --user "
    assert_no_grep "$STUB_DIR/calls.log" '^systemd-run XDG_RUNTIME_DIR= '
    # Заданный — не трогается.
    XDG_RUNTIME_DIR=/run/user/4242 local_deploy "$c0" auto
    assert_code 0
    assert_grep "$STUB_DIR/calls.log" '^systemd-run XDG_RUNTIME_DIR=/run/user/4242 --user '
    return 0
}

# --------------------------------------------------------------------------------------
# --notify
# --------------------------------------------------------------------------------------

t_notify_token_not_in_argv() {
    _tw_notify 'Выкат ✅ "кавычки" и \обратная'
    assert_code 0
    assert_eq '' "$(cat "$T/out")$(cat "$T/err")" "вывод --notify"
    assert_eq 1 "$(tg_count)"
    assert_eq 'Выкат ✅ "кавычки" и \обратная' "$(_tw_tg_text 1)"
    assert_grep "$STUB_DIR/tg/1.meta" '^chat_id=42$'
    assert_grep "$STUB_DIR/tg/1.meta" '^url=https://api\.telegram\.org/bot<token>/sendMessage$'
    assert_grep "$STUB_DIR/tg/1.meta" '^token_matches_env=yes$'
    assert_grep "$STUB_DIR/calls.log" '^curl --max-time 10 -sS --config -$'
    assert_no_grep "$STUB_DIR/calls.log" 'tg-secret-123'
    assert_no_grep "$(_tw_log)" 'tg-secret-123'
    # Отправка из потока обёртки (занятая блокировка) — тоже без токена в argv.
    use_fake_executor
    local c0
    c0=$(commit_c0)
    _tw_hold_lock
    ssh_deploy "$c0 auto"
    assert_code 2
    assert_eq 2 "$(tg_count)"
    assert_no_grep "$STUB_DIR/calls.log" 'tg-secret-123'
    return 0
}

t_notify_failure_keeps_exit_code() {
    local c0
    printf 'x' | STUB_TG_FAIL=1 bash "$WRAPPER" --notify >"$T/out" 2>"$T/err"
    assert_code 0 "--notify при сбое Telegram"
    assert_eq '' "$(cat "$T/out")$(cat "$T/err")"
    assert_grep "$(_tw_log)" 'Telegram: отправка не удалась'
    assert_eq 0 "$(tg_count)"

    use_fake_executor
    c0=$(commit_c0)
    STUB_TG_FAIL=1 STUB_FAKE_RESULT=0 ssh_deploy "$c0 auto"
    assert_code 0 "итог исполнителя при сбое Telegram"
    _tw_inprogress "$c0" build "$c0"
    STUB_TG_FAIL=1 ssh_deploy "$c0 auto"
    assert_code 4 "прерванный при сбое Telegram"
    assert_eq 'result=4 interrupted' "$(cat "$T/out")"
    rm -f "$BASE/state/inprogress"
    _tw_hold_lock
    STUB_TG_FAIL=1 ssh_deploy "$c0 auto"
    assert_code 2 "занято при сбое Telegram"
    assert_eq 'result=2 busy' "$(cat "$T/out")"
    assert_eq 0 "$(tg_count)"
    return 0
}

t_notify_secret_filter() {
    local text
    _tw_notify 'db pg-pass-456 tok tg-secret-123 dj stand-secret-key-0001 ok'
    assert_code 0
    assert_eq 'db *** tok *** dj *** ok' "$(_tw_tg_text 1)"
    assert_no_grep "$(_tw_log)" 'pg-pass-456|tg-secret-123|stand-secret-key-0001'

    # Пустые и короткие значения не заменяются; длинное значение — целиком, а не по частям.
    printf 'EMAIL_PASS=\nAPI_KEY=abc\nSHORT_TOKEN=12345\nLONG_SECRET=tg-secret-123-extended\nexport PASSWORD_HINT=***\n' \
        >>"$BASE/shared/.env"
    text=$'abc 12345 обычный текст\n\nвторая строка: abc *** [x] $HOME'
    _tw_notify "$text"
    assert_code 0
    assert_eq "$text" "$(_tw_tg_text 2)" "обычный текст испорчен"
    _tw_notify 'полный tg-secret-123-extended и tg-secret-123'
    assert_eq 'полный *** и ***' "$(_tw_tg_text 3)"

    # Метасимволы шаблона и замены в значении — замена литеральная.
    printf '%s\n' 'WEIRD_SECRET=p*s?w[0]&x\y' >>"$BASE/shared/.env"
    _tw_notify 'a p*s?w[0]&x\y b pXsYw0&x\y c p*s?w[0]'
    assert_eq 'a *** b pXsYw0&x\y c p*s?w[0]' "$(_tw_tg_text 4)"
    return 0
}

t_notify_env_dotenv_syntax() {
    # Синтаксис python-dotenv (так .env читает Django): пробелы вокруг «=», отступ, export с
    # несколькими пробелами, комментарии после значения, кавычки с комментарием, экранирование.
    printf '%s\n' \
        'DB_PASSWORD=hunter2secret  # prod' \
        '   DJANGO_SECRET_KEY = spaced-secret-val' \
        'API_TOKEN="quoted-abc-123" # c' \
        'TELEGRAM_BOT_TOKEN=tg-secret-123 # bot' \
        'DEPLOY_NOTIFY_CHAT_ID=42   # чат' \
        "export   EXTRA_PASS='single q-val' # x" \
        'OTHER_SECRET="dq \"esc\" val#1"' \
        'UNTERMINATED_SECRET="open-quote-val' >"$BASE/shared/.env"
    _tw_notify 'a hunter2secret b spaced-secret-val c quoted-abc-123 d tg-secret-123 e single q-val f dq "esc" val#1 g open-quote-val h hunter2secret  # prod'
    assert_code 0 "--notify"
    assert_eq 1 "$(tg_count)" "отправка с токеном, за которым комментарий"
    assert_eq 'a *** b *** c *** d *** e *** f *** g *** h ***' "$(_tw_tg_text 1)"
    assert_grep "$STUB_DIR/tg/1.meta" '^chat_id=42$'
    assert_grep "$STUB_DIR/tg/1.meta" '^token_matches_env=yes$'
    assert_grep "$STUB_DIR/tg/1.meta" '^url=https://api\.telegram\.org/bot<token>/sendMessage$'
    assert_no_grep "$STUB_DIR/calls.log" 'tg-secret-123'
    assert_no_grep "$(_tw_log)" 'hunter2secret|spaced-secret-val|quoted-abc-123|tg-secret-123|single q-val|open-quote-val'
    return 0
}

t_notify_truncates_long_message() {
    local long tail='…(обрезано, полный текст в deploy.log)' sent exact
    export LC_ALL=C.UTF-8
    long=$(printf 'Щ%.0s' {1..5000})
    long="${long}КОНЕЦ"
    # Локаль вызывающего не важна: обрезка — по символам, а не байтам.
    printf '%s' "$long" | LC_ALL=C bash "$WRAPPER" --notify >"$T/out" 2>"$T/err"
    assert_code 0
    assert_eq 1 "$(tg_count)"
    sent=$(_tw_tg_text 1)
    ((${#sent} <= 4000)) || fail "длина отправленного ${#sent} > 4000"
    ((${#sent} >= 3900)) || fail "обрезано слишком сильно: ${#sent}"
    [[ $sent == Щ* ]] || fail "начало потеряно"
    [[ $sent == *"$tail" ]] || fail "нет пометки об обрезке: …${sent: -60}"
    [[ $sent != *КОНЕЦ* ]] || fail "конец не обрезан"
    iconv -f UTF-8 -t UTF-8 "$STUB_DIR/tg/1.txt" >/dev/null 2>&1 || fail "отправлен битый UTF-8"
    assert_grep "$(_tw_log)" 'КОНЕЦ'

    # Ровно 4000 символов — без обрезки.
    exact=$(printf 'ж%.0s' {1..4000})
    _tw_notify "$exact"
    assert_eq "$exact" "$(_tw_tg_text 2)" "4000 символов обрезаны"
    _tw_notify "${exact}ы"
    [[ $(_tw_tg_text 3) == *"$tail" ]] || fail "4001 символ не обрезан"
    return 0
}

t_notify_env_crlf_and_quotes() {
    printf '%s\r\n' 'DJANGO_SECRET_KEY=plain-secret-000' 'TELEGRAM_BOT_TOKEN="tg-secret-123"' \
        'DEPLOY_NOTIFY_CHAT_ID=1' "export DEPLOY_NOTIFY_CHAT_ID='42'" "DB_PASSWORD='pg pass 456'" \
        'export API_TOKEN="quoted-token-789"' >"$BASE/shared/.env"
    _tw_notify $'пароль pg pass 456, токен quoted-token-789, ключ plain-secret-000, tg tg-secret-123, «x» "y"'
    assert_code 0
    assert_eq 1 "$(tg_count)"
    assert_eq 'пароль ***, токен ***, ключ ***, tg ***, «x» "y"' "$(_tw_tg_text 1)"
    assert_grep "$STUB_DIR/tg/1.meta" '^chat_id=42$'
    assert_grep "$STUB_DIR/tg/1.meta" '^token_matches_env=yes$'
    assert_grep "$STUB_DIR/tg/1.meta" '^url=https://api\.telegram\.org/bot<token>/sendMessage$'
    assert_no_grep "$(_tw_log)" 'pg pass 456|quoted-token-789|plain-secret-000'
    return 0
}

t_notify_empty_chat_id_only_logs() {
    local c0
    sed -i 's/^DEPLOY_NOTIFY_CHAT_ID=.*/DEPLOY_NOTIFY_CHAT_ID=/' "$BASE/shared/.env"
    _tw_notify 'сообщение-в-журнал-1'
    assert_code 0
    assert_eq 0 "$(tg_count)"
    assert_eq 0 "$(calls_count '^curl ')" "curl без chat_id"
    assert_grep "$(_tw_log)" 'сообщение-в-журнал-1'
    sed -i '/^DEPLOY_NOTIFY_CHAT_ID=/d' "$BASE/shared/.env"
    _tw_notify 'сообщение-в-журнал-2'
    assert_code 0
    assert_eq 0 "$(calls_count '^curl ')" "curl без строки chat_id"
    assert_grep "$(_tw_log)" 'сообщение-в-журнал-2'

    # Поток обёртки: прерванный выкат без chat_id — тот же код, сообщение в журнале.
    use_fake_executor
    c0=$(commit_c0)
    _tw_inprogress "$c0" build "$c0"
    ssh_deploy "$c0 auto"
    assert_code 4
    assert_eq 0 "$(calls_count '^curl ')"
    assert_grep "$(_tw_log)" "прерванный выкат $c0 на шаге build"
    return 0
}
