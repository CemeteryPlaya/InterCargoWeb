#!/usr/bin/env bash
# Тесты отложенного выката (спека autofix 5.7): проверки сессии прихода №1 (после hold, по
# текущему релизу) и №2 (между миграциями и переключением, по новому релизу) через
# `manage.py deploy_guard`; итог 2 arrival-busy и таймер повтора на SHA; жизненный цикл
# state/deferred — снятие (а), вытеснение (б), отставший тик (б′), перенос (в), сдача (г).
# Тик таймера моделируется отдельным `local_deploy <sha> auto` (STUB_RUN_TIMERS не нужен).
# Стаб venv-python: STUB_GUARD_BUSY=<номера вызовов deploy_guard через запятую | all> — «занято»,
# STUB_GUARD_RC=<код> — сбой команды. Общие помощники _ts_* и _TS_OK_AUTO — из t_switch.sh.
# Раннер: bash deploy/tests/test_deploy.sh '^t_deferred'

# --------------------------------------------------------------------------------------
# Помощники (префикс _td_)
# --------------------------------------------------------------------------------------

readonly _TD_GUARD='ops/management/commands/deploy_guard.py'
readonly _TD_STOP='^systemctl --user stop cargointer-deferred-\*\.timer$'
readonly _TD_RUN='^systemd-run .*--unit=cargointer-deferred-'
readonly _TD_BUSY1=$'step=fetch ok\nstep=preflight ok\nstep=direction ok\nstep=hold skip\nresult=2 arrival-busy'
readonly _TD_BUSY2=$'step=fetch ok\nstep=preflight ok\nstep=direction ok\nstep=hold ok\nstep=build ok\nstep=check-migrations ok\nstep=plan ok\nstep=backup ok\nstep=migrate ok\nresult=2 arrival-busy'
readonly _TD_SUPERSEDED=$'step=fetch skip\nresult=0 superseded'

_td_log() {
    printf '%s\n' "$BASE/shared/logs/deploy.log"
}

# _td_expect CODE WORD [ОПИСАНИЕ] — код и итоговая строка последнего запуска обёртки.
_td_expect() {
    local rc
    rc=$(cat "$T/code")
    [[ $rc == "$1" ]] ||
        fail "код выхода $rc, ожидался $1${3:+ ($3)}; out: $(_short "$T/out"); журнал: $(tail -n 12 "$(_td_log)" | tr '\n' '|')"
    assert_eq "result=$1 $2" "$(tail -n 1 "$T/out")" "итог${3:+ ($3)}"
    assert_only_status_lines "$T/out"
    assert_eq '' "$(cat "$T/err")" "stderr${3:+ ($3)}"
}

# _td_base — C0, G (с командой deploy_guard) в main, current = G.
_td_base() {
    C0=$(commit_c0)
    G=$(commit "g: deploy_guard" "$_TD_GUARD=# deploy_guard (стенд)")
    install_current "$G"
    TG0=$(tg_count)
}

_td_tg_new() {
    printf '%s\n' "$(($(tg_count) - TG0))"
}

_td_tg_last() {
    cat "$STUB_DIR/tg/$(tg_count).txt"
}

# _td_last ERE — номер последней строки calls.log по ERE (нет — 0).
_td_last() {
    local n
    n=$(grep -En -- "$1" "$STUB_DIR/calls.log" | tail -n 1 | cut -d: -f1)
    printf '%s\n' "${n:-0}"
}

_td_guard_calls() {
    calls_count '^venv-python .*manage\.py deploy_guard$'
}

# _td_timer_on SHA — последний поставленный таймер повтора — на SHA и не снят после постановки.
_td_timer_on() {
    local run stop line
    run=$(_td_last "$_TD_RUN")
    stop=$(_td_last "$_TD_STOP")
    ((run > 0)) || fail "таймер повтора не ставился"
    ((run > stop)) || fail "таймер повтора снят (stop в строке $stop после постановки в строке $run)"
    line=$(sed -n "${run}p" "$STUB_DIR/calls.log")
    [[ $line == *" --unit=cargointer-deferred-${1:0:7}-"[0-9]*-[0-9a-f]*" "* ]] ||
        fail "последний таймер повтора не на ${1:0:7}: «$line»"
}

# _td_timer_off — таймер повтора снят: stop после последней постановки.
_td_timer_off() {
    local run stop
    run=$(_td_last "$_TD_RUN")
    stop=$(_td_last "$_TD_STOP")
    ((stop > run)) || fail "таймер повтора не снят (постановка — строка $run, stop — строка $stop)"
}

# _td_defer SHA — первый запуск SHA при «занято» на проверке №1: 2 arrival-busy, отсрочка SHA.
_td_defer() {
    STUB_GUARD_BUSY=all ssh_deploy "$1 auto"
    _td_expect 2 arrival-busy "отсрочка ${1:0:7}"
    assert_eq "$1" "$(state_value deferred sha)" "state/deferred после отсрочки"
}

# _td_deadline — ожидаемый срок сдачи текущей отсрочки в сообщении ⏸ (как deferred_deadline).
_td_deadline() {
    local t=$(($(state_value deferred first_at) + 19800))
    if [[ -e ${TZDIR:-/usr/share/zoneinfo}/Asia/Almaty ]]; then
        printf '%s (Алматы)\n' "$(TZ=Asia/Almaty date -d "@$t" +%H:%M)"
    else
        printf '%s UTC\n' "$(TZ=UTC date -d "@$t" +%H:%M)"
    fi
}

# _td_age_first_at SECONDS — сдвинуть first_at отсрочки на SECONDS в прошлое.
_td_age_first_at() {
    local sha attempts
    sha=$(state_value deferred sha)
    attempts=$(state_value deferred attempts)
    printf 'sha=%s\nfirst_at=%s\nattempts=%s\n' "$sha" "$(($(date +%s) - $1))" "$attempts" \
        >"$BASE/state/deferred"
}

# --------------------------------------------------------------------------------------
# Свободно / занято
# --------------------------------------------------------------------------------------

t_deferred_free_deploys() {
    local s1
    _td_base
    s1=$(commit "s1" docs/1.txt=1)
    ssh_deploy "$s1 auto"
    _td_expect 0 deployed
    assert_eq "$_TS_OK_AUTO" "$(cat "$T/out")" "строки статуса — без новых шагов"
    # №1 — по текущему релизу, №2 — по новому, №1 раньше сборки.
    assert_eq 2 "$(_td_guard_calls)" "вызовы deploy_guard"
    assert_eq 1 "$(calls_count "^venv-python DSM=cargo\\.settings cwd=$BASE/releases/$G .*manage\\.py deploy_guard\$")" "№1 — текущий релиз"
    assert_eq 1 "$(calls_count "^venv-python DSM=cargo\\.settings cwd=$BASE/releases/$s1 .*manage\\.py deploy_guard\$")" "№2 — новый релиз"
    _ts_before 'manage\.py deploy_guard$' 'manage\.py check --deploy' "проверка №1 раньше сборки"
    assert_no_file "$BASE/state/deferred"
    assert_eq 0 "$(calls_count "$_TD_RUN")" "таймер повтора"
    # Нет state/deferred — снятие ничего не вызывает.
    assert_eq 0 "$(calls_count '^systemctl --user (stop|reset-failed) cargointer-deferred')" "systemctl без отсрочки"
    assert_no_grep "$(_ts_tg_last)" 'отложенный выкат'
    return 0
}

t_deferred_busy_check1_nothing_built() {
    local s1 line msg
    _td_base
    s1=$(commit "s1" docs/1.txt=1)
    STUB_GUARD_BUSY=1 ssh_deploy "$s1 auto"
    _td_expect 2 arrival-busy
    assert_eq "$_TD_BUSY1" "$(cat "$T/out")" "строки статуса: hold — skip"
    assert_eq 1 "$(_td_guard_calls)" "вызовы deploy_guard"
    assert_no_file "$BASE/releases/$s1"
    assert_eq 0 "$(calls_count 'manage\.py (check --deploy|collectstatic)')" "сборки нет"
    assert_link_to "$BASE/current" "$G"
    _ts_clean_exit
    # state/deferred: sha, first_at (эпоха), attempts=1.
    assert_eq "$s1" "$(state_value deferred sha)" "deferred sha"
    assert_eq 1 "$(state_value deferred attempts)" "deferred attempts"
    [[ $(state_value deferred first_at) =~ ^[0-9]+$ ]] || fail "first_at не эпоха: $(_short "$BASE/state/deferred")"
    # Таймер: сначала stop и reset-failed по маске, затем повторяющийся транзиентный таймер.
    _ts_before "$_TD_STOP" '^systemctl --user reset-failed cargointer-deferred-\*$' "stop раньше reset-failed"
    _ts_before '^systemctl --user reset-failed cargointer-deferred-\*$' "$_TD_RUN" "reset-failed раньше постановки"
    _td_timer_on "$s1"
    line=$(grep -E "$_TD_RUN" "$STUB_DIR/calls.log")
    [[ $line == "systemd-run XDG_RUNTIME_DIR=/run/user/$(id -u) --user --collect --on-active=10m --on-unit-active=10m --unit=cargointer-deferred-${s1:0:7}-"[0-9]*-[0-9a-f]*" --setenv=CARGOINTER_DEPLOY_CONF="*"deploy.conf /bin/bash $WRAPPER $s1 auto" ]] ||
        fail "постановка таймера: «$line»"
    compgen -G "$STUB_DIR/units/cargointer-deferred-${s1:0:7}-*.timer" >/dev/null || fail "нет юнита таймера"
    # Сообщение ⏸ — без хвоста журнала; крайний срок — first_at + 5 ч 30 мин по Алматы.
    assert_eq 1 "$(_td_tg_new)" "сообщений"
    msg=$(_td_tg_last)
    [[ $msg == "⏸ выкат ${s1:0:7} отложен: идёт приход (сессия id=77); повтор каждые 10 мин до $(_td_deadline); ускорить — поставить сессию на паузу"* ]] ||
        fail "сообщение: «$msg» (ожидался срок $(_td_deadline))"
    [[ $msg != *'журнал (последние'* ]] || fail "в сообщении хвост журнала: «$msg»"
    return 0
}

t_deferred_busy_check2_release_kept() {
    local s1
    _td_base
    s1=$(commit "s1" docs/1.txt=1 "myprofile/migrations/0002_x.py=# x")
    STUB_GUARD_BUSY=2 ssh_deploy "$s1 auto"
    _td_expect 2 arrival-busy
    assert_eq "$_TD_BUSY2" "$(cat "$T/out")" "строки статуса"
    assert_eq 2 "$(_td_guard_calls)" "вызовы deploy_guard"
    # Релиз собран и сохранён (миграции применены), не переключён; сервисы не трогались.
    assert_file "$BASE/releases/$s1/REVISION"
    assert_grep "$STUB_DIR/applied" '^myprofile\.0002_x$'
    _ts_before 'manage\.py migrate --noinput' "cwd=$BASE/releases/$s1 .*manage\\.py deploy_guard\$" "№2 после миграций"
    assert_link_to "$BASE/current" "$G"
    assert_eq 0 "$(calls_count '^sudo ')" "перезапусков и остановок нет"
    _ts_clean_exit
    _td_timer_on "$s1"
    assert_eq "$s1" "$(state_value deferred sha)"
    return 0
}

t_deferred_retry_same_sha_deploys() {
    local s1
    _td_base
    s1=$(commit "s1" docs/1.txt=1)
    _td_defer "$s1"
    # Тик: приход кончился.
    local_deploy "$s1" auto
    _td_expect 0 deployed "тик"
    assert_link_to "$BASE/current" "$s1"
    assert_grep "$(_ts_tg_last)" '^отложенный выкат дождался окончания прихода$'
    assert_no_file "$BASE/state/deferred"
    [[ $(state_value deferred.last last) == "$s1 "[0-9]*" own" ]] || fail "deferred.last: $(_short "$BASE/state/deferred.last")"
    _td_timer_off
    return 0
}

t_deferred_timer_once_per_sha() {
    local s1 first
    _td_base
    s1=$(commit "s1" docs/1.txt=1)
    _td_defer "$s1"
    first=$(state_value deferred first_at)
    STUB_GUARD_BUSY=all local_deploy "$s1" auto
    _td_expect 2 arrival-busy "тик 1"
    assert_eq "$_TD_BUSY1" "$(cat "$T/out")" "строки статуса тика"
    STUB_GUARD_BUSY=all local_deploy "$s1" auto
    _td_expect 2 arrival-busy "тик 2"
    assert_eq 1 "$(calls_count "$_TD_RUN")" "таймер ставится один раз на SHA"
    assert_eq 1 "$(calls_count "$_TD_STOP")" "повторы таймер не трогают"
    _td_timer_on "$s1"
    assert_eq 3 "$(state_value deferred attempts)" "attempts"
    assert_eq "$first" "$(state_value deferred first_at)" "first_at не меняется"
    assert_eq 1 "$(_td_tg_new)" "повторный arrival-busy — без сообщения"
    return 0
}

t_deferred_old_release_without_command() {
    local s1
    C0=$(commit_c0)
    install_current "$C0"
    s1=$(commit "s1" docs/1.txt=1)
    STUB_GUARD_BUSY=all ssh_deploy "$s1 auto"
    _td_expect 0 deployed
    assert_eq 0 "$(_td_guard_calls)" "в релизах нет команды — не вызывается"
    assert_grep "$(_td_log)" "deploy_guard: в релизе $C0 нет команды — считаем свободно"
    assert_grep "$(_td_log)" "deploy_guard: в релизе $s1 нет команды — считаем свободно"
    return 0
}

t_deferred_guard_failure_is_free() {
    local s1
    _td_base
    s1=$(commit "s1" docs/1.txt=1)
    STUB_GUARD_RC=1 ssh_deploy "$s1 auto"
    _td_expect 0 deployed
    assert_eq 2 "$(_td_guard_calls)"
    assert_grep "$(_td_log)" 'deploy_guard \([0-9a-f]+\): код 1 — проверка не выполнена, считаем свободно'
    assert_grep "$(_ts_tg_last)" '^проверка сессии прихода не выполнилась \(код 1\) — выкат продолжен$'
    assert_no_file "$BASE/state/deferred"
    return 0
}

# --------------------------------------------------------------------------------------
# Жизненный цикл state/deferred
# --------------------------------------------------------------------------------------

t_deferred_foreign_results_keep() {
    local a b
    _td_base
    a=$(commit "a" docs/a.txt=1)
    _td_defer "$a"
    # Чужой отказ: rollback на текущий релиз.
    ssh_deploy "$G rollback"
    _td_expect 2 refused "rollback на current"
    assert_eq "$a" "$(state_value deferred sha)" "отсрочка A после чужого refused"
    _td_timer_on "$a"
    # Чужой held: B с ручными шагами (задержка — до проверки №1).
    b=$(commit "b" deploy/manual/9.9.1.txt=шаги)
    STUB_GUARD_BUSY=all ssh_deploy "$b auto"
    _td_expect 5 held "B с deploy/manual"
    assert_eq "$a" "$(state_value deferred sha)" "отсрочка A после чужого held"
    _td_timer_on "$a"
    assert_eq 1 "$(_td_guard_calls)" "held — до проверки №1"
    return 0
}

t_deferred_foreign_noop_keeps() {
    local x
    C0=$(commit_c0)
    # X — не в истории current (как после переписанной истории): (б′) к G не применяется.
    x=$(commit_side side "x" docs/x.txt=1)
    G=$(commit "g: deploy_guard" "$_TD_GUARD=# deploy_guard (стенд)")
    install_current "$G"
    printf 'sha=%s\nfirst_at=%s\nattempts=1\n' "$x" "$(date +%s)" >"$BASE/state/deferred"
    ssh_deploy "$G auto"
    _td_expect 0 noop
    assert_eq "$x" "$(state_value deferred sha)" "чужой noop отсрочку не снимает"
    assert_eq 0 "$(calls_count "$_TD_STOP")" "таймер не снимается"
    assert_no_file "$BASE/state/deferred.last"
    return 0
}

t_deferred_superseded_by_newer_head() {
    local a b msg
    _td_base
    a=$(commit "a" docs/a.txt=1)
    _td_defer "$a"
    b=$(commit "b" docs/b.txt=1)
    # Тик A: голова main уже B — (б).
    STUB_GUARD_BUSY=all local_deploy "$a" auto
    _td_expect 0 superseded
    assert_eq "$_TD_SUPERSEDED" "$(cat "$T/out")" "строки статуса"
    assert_eq 1 "$(_td_guard_calls)" "тик не проверял приход"
    assert_link_to "$BASE/current" "$G"
    assert_no_file "$BASE/state/deferred"
    [[ $(state_value deferred.last last) == "$a "[0-9]*" own" ]] || fail "deferred.last: $(_short "$BASE/state/deferred.last")"
    _td_timer_off
    assert_eq 2 "$(_td_tg_new)" "сообщения: отсрочка и вытеснение"
    msg=$(_td_tg_last)
    [[ $msg == "⏭ выкат ${a:0:7} вытеснен ${b:0:7}: более новый коммит выкатит свой запуск"* ]] ||
        fail "сообщение: «$msg»"
    [[ $msg != *'журнал (последние'* ]] || fail "в сообщении хвост журнала"
    _ts_clean_exit
    return 0
}

t_deferred_expired_only_when_busy() {
    local a msg
    _td_base
    a=$(commit "a" docs/a.txt=1)
    _td_defer "$a"
    _td_age_first_at $((5 * 3600 + 30 * 60 + 5))
    STUB_GUARD_BUSY=all local_deploy "$a" auto
    _td_expect 3 deferred-expired
    assert_eq "${_TD_BUSY1/result=2 arrival-busy/result=3 deferred-expired}" "$(cat "$T/out")" "строки статуса"
    assert_no_file "$BASE/releases/$a"
    assert_no_file "$BASE/state/deferred"
    _td_timer_off
    assert_eq 2 "$(_td_tg_new)" "сообщения: отсрочка и сдача"
    msg=$(_td_tg_last)
    [[ $msg == "⚠️ отложенный выкат ${a:0:7} не дождался окончания прихода"*"не выкачено, сайт не тронут; Run workflow auto позже"* ]] ||
        fail "сообщение: «$msg»"
    [[ $msg != *'журнал (последние'* ]] || fail "в сообщении хвост журнала"
    # Сдача — свой итог (own): явный повтор того же SHA позже — обычный выкат, не «вытеснен».
    [[ $(state_value deferred.last last) == "$a "[0-9]*" own" ]] || fail "deferred.last: $(_short "$BASE/state/deferred.last")"
    local_deploy "$a" auto
    _td_expect 0 deployed "повтор после сдачи"
    assert_link_to "$BASE/current" "$a"
    return 0
}

t_deferred_expired_but_free_deploys() {
    local a
    _td_base
    a=$(commit "a" docs/a.txt=1)
    _td_defer "$a"
    _td_age_first_at $((6 * 3600))
    local_deploy "$a" auto
    _td_expect 0 deployed "срок вышел, но свободно — обычный выкат"
    assert_link_to "$BASE/current" "$a"
    assert_no_file "$BASE/state/deferred"
    _td_timer_off
    return 0
}

t_deferred_ssh_newer_free_clears_then_late_tick_quiet() {
    local a b tg
    _td_base
    a=$(commit "a" docs/a.txt=1)
    _td_defer "$a"
    b=$(commit "b" docs/b.txt=1)
    # SSH-выкат B при свободном складе: выкачен, отсрочка A снята (current изменился).
    ssh_deploy "$b auto"
    _td_expect 0 deployed "B"
    assert_link_to "$BASE/current" "$b"
    assert_no_file "$BASE/state/deferred"
    [[ $(state_value deferred.last last) == "$a "[0-9]*" other" ]] || fail "deferred.last: $(_short "$BASE/state/deferred.last")"
    _td_timer_off
    assert_no_grep "$(_ts_tg_last)" 'отложенный выкат дождался'
    # Отставший тик A после выката B — тихий superseded (б′), без отказа.
    tg=$(tg_count)
    local_deploy "$a" auto
    _td_expect 0 superseded "тик A"
    assert_eq "$_TD_SUPERSEDED" "$(cat "$T/out")" "строки статуса тика"
    assert_eq "$tg" "$(tg_count)" "тихий — без сообщения"
    assert_link_to "$BASE/current" "$b"
    # Вне окна 30 мин старый SHA — по-прежнему отказ.
    printf 'last=%s %s other\n' "$a" "$(($(date +%s) - 31 * 60))" >"$BASE/state/deferred.last"
    local_deploy "$a" auto
    _td_expect 2 refused "старый SHA вне окна"
    return 0
}

t_deferred_ssh_newer_busy_moves_timer() {
    local a b tg
    _td_base
    a=$(commit "a" docs/a.txt=1)
    _td_defer "$a"
    b=$(commit "b" docs/b.txt=1)
    # SSH-выкат B при занятом складе: B отложен (first_at заново), таймер на B.
    STUB_GUARD_BUSY=all ssh_deploy "$b auto"
    _td_expect 2 arrival-busy "B"
    assert_eq "$b" "$(state_value deferred sha)" "отсрочка перенесена на B"
    assert_eq 1 "$(state_value deferred attempts)" "attempts B"
    _td_timer_on "$b"
    assert_eq 2 "$(calls_count "$_TD_RUN")" "таймер A и таймер B"
    assert_eq 2 "$(_td_tg_new)" "сообщение ⏸ и для B"
    # Тик A ждал блокировку во время отсрочки B — тихий superseded, отсрочка B сохранена.
    tg=$(tg_count)
    STUB_GUARD_BUSY=all local_deploy "$a" auto
    _td_expect 0 superseded "тик A"
    assert_eq "$_TD_SUPERSEDED" "$(cat "$T/out")" "строки статуса тика"
    assert_eq "$b" "$(state_value deferred sha)" "отсрочка B после тика A"
    _td_timer_on "$b"
    assert_eq "$tg" "$(tg_count)" "тихий — без сообщения"
    assert_no_file "$BASE/state/deferred.last"
    return 0
}

# --------------------------------------------------------------------------------------
# Раунд исправлений 1: сбои проверки, тихие флаги и TERM, повторная постановка, отставшие тики
# --------------------------------------------------------------------------------------

# I1: сбой внутри команды (БД) — выход 4 и «guard_error <класс>»: свободно, журнал выката (в том
# числе stderr команды) и строка в сообщении.
t_deferred_guard_python_failure_is_free() {
    local s1
    _td_base
    s1=$(commit "s1" docs/1.txt=1)
    STUB_GUARD_RC=4 ssh_deploy "$s1 auto"
    _td_expect 0 deployed
    assert_eq 2 "$(_td_guard_calls)"
    assert_grep "$(_td_log)" '^deploy_guard: проверка не выполнена \(DatabaseError\)$'
    assert_grep "$(_td_log)" 'deploy_guard \([0-9a-f]+\): guard_error DatabaseError — проверка не выполнена, считаем свободно'
    assert_grep "$(_ts_tg_last)" '^проверка сессии прихода не выполнилась \(guard_error DatabaseError\) — выкат продолжен$'
    assert_no_grep "$(_td_log)" 'сессии прихода нет'
    return 0
}

t_deferred_guard_timeout_is_free() {
    local s1
    _td_base
    s1=$(commit "s1" docs/1.txt=1)
    STUB_GUARD_RC=124 ssh_deploy "$s1 auto"
    _td_expect 0 deployed
    assert_grep "$(_ts_tg_last)" '^проверка сессии прихода не выполнилась \(таймаут 60 с\) — выкат продолжен$'
    return 0
}

# I3: TERM во время тихого повтора — итог 4 interrupted всё равно сообщается (🛑), а не тихо.
t_deferred_term_during_quiet_retry_messages() {
    local a tg msg
    _td_base
    a=$(commit "a" docs/a.txt=1)
    _td_defer "$a"
    tg=$(tg_count)
    STUB_GUARD_BUSY=all STUB_SIGNAL_ON='venv-python:deploy_guard' STUB_SIGNAL=TERM local_deploy "$a" auto
    _td_expect 4 interrupted "TERM во время проверки"
    assert_grep "$STUB_DIR/calls.log" '^SIGNAL TERM pid='
    assert_eq $((tg + 1)) "$(tg_count)" "interrupted сообщается"
    msg=$(_td_tg_last)
    [[ $msg == '🛑 прерван сигналом TERM на шаге hold'* ]] || fail "сообщение: «$msg»"
    assert_file "$BASE/state/inprogress"
    # Свой итог (не arrival-busy) — отсрочка снята по (а): напоминания дальше — abort.
    assert_no_file "$BASE/state/deferred"
    _td_timer_off
    return 0
}

# M1: тик своего SHA, которому нужна новая постановка (отсрочки нет — неверный sha=), ставит
# таймер под новым именем (cargointer-deferred-<sha7>-<runid>), после stop по маске.
t_deferred_rearm_from_own_tick_unique_unit() {
    local a first second
    _td_base
    a=$(commit "a" docs/a.txt=1)
    _td_defer "$a"
    first=$(grep -E "$_TD_RUN" "$STUB_DIR/calls.log" | sed -E 's/.*--unit=([^ ]+).*/\1/')
    printf 'sha=мусор\nfirst_at=1\nattempts=1\n' >"$BASE/state/deferred"
    STUB_GUARD_BUSY=all local_deploy "$a" auto
    _td_expect 2 arrival-busy "тик A, отсрочка поставлена заново"
    assert_eq 2 "$(calls_count "$_TD_RUN")" "вторая постановка"
    second=$(grep -E "$_TD_RUN" "$STUB_DIR/calls.log" | tail -n 1 | sed -E 's/.*--unit=([^ ]+).*/\1/')
    [[ $first != "$second" ]] || fail "имя юнита таймера повторилось: $first"
    _td_timer_on "$a"
    assert_eq "$a" "$(state_value deferred sha)"
    assert_eq 1 "$(state_value deferred attempts)"
    return 0
}

# M4: state/deferred с неверным sha= — любой итог удаляет его и снимает таймер.
t_deferred_invalid_sha_cleared() {
    local s1
    _td_base
    s1=$(commit "s1" docs/1.txt=1)
    printf 'sha=не-sha\nfirst_at=1\nattempts=1\n' >"$BASE/state/deferred"
    ssh_deploy "$s1 auto"
    _td_expect 0 deployed
    assert_no_file "$BASE/state/deferred"
    assert_no_file "$BASE/state/deferred.last"
    assert_eq 1 "$(calls_count "$_TD_STOP")" "таймер снят"
    assert_grep "$(_td_log)" 'state/deferred без верного sha= — удаляется, таймер повтора снимается'
    return 0
}

# M2: отложен A; rollback (current сменился — отсрочка снята, other); тик A, ждавший блокировку,
# — тихий superseded, A поверх отката не выкатывается.
t_deferred_stale_tick_after_rollback_quiet() {
    local a1 a tg
    _td_base
    a1=$(commit "a1" docs/a1.txt=1)
    ssh_deploy "$a1 auto"
    _td_expect 0 deployed "a1"
    a=$(commit "a" docs/a.txt=1)
    _td_defer "$a"
    ssh_deploy "$G rollback"
    _td_expect 0 rolled-back-to-target "rollback на G"
    assert_link_to "$BASE/current" "$G"
    assert_no_file "$BASE/state/deferred"
    [[ $(state_value deferred.last last) == "$a "[0-9]*" other" ]] || fail "deferred.last: $(_short "$BASE/state/deferred.last")"
    _td_timer_off
    tg=$(tg_count)
    local_deploy "$a" auto
    _td_expect 0 superseded "отставший тик A после rollback"
    assert_eq "$_TD_SUPERSEDED" "$(cat "$T/out")" "строки статуса тика"
    assert_eq "$tg" "$(tg_count)" "тихий — без сообщения"
    assert_link_to "$BASE/current" "$G"
    assert_no_file "$BASE/releases/$a"
    return 0
}
