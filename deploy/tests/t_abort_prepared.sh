#!/usr/bin/env bash
# Тесты Задачи 19 (1б): abort подготовленного релиза (state/prepared), прерванного prepare и
# прерванного finish (со stop и без), неявный abort в rollback при state/prepared (спека
# «Исполнитель», шаги 0 и 5; «Провал»; «Сигналы»; «Проверка при загрузке»).
# Помощники без префикса _tap_ — из t_abort.sh (_ta_*) и t_finish.sh (_tf_*): раннер подключает
# все t_*.sh. Исполнитель — настоящий (commit_c0 копирует рабочий deploy/).
# Раннер: bash deploy/tests/test_deploy.sh abortp_

# --------------------------------------------------------------------------------------
# Помощники (префикс _tap_)
# --------------------------------------------------------------------------------------

# _tap_c0 — C0 в main и current = C0 (переход через --bootstrap).
_tap_c0() {
    C0=$(commit_c0)
    install_current "$C0"
}

# _tap_kill_finish SHA STATE_STEP [ОПИСАНИЕ] — finish SHA (ключи STUB_* — из окружения вызова)
# убит: 4 executor-died, inprogress mode=finish со step=STATE_STEP. Затем calls.log и sudo.log
# очищаются.
_tap_kill_finish() {
    _ta_expect 4 executor-died "${3:-finish убит}"
    assert_eq finish "$(state_value inprogress mode)" "inprogress.mode"
    assert_eq "$2" "$(state_value inprogress step)" "inprogress.step"
    assert_eq "$1" "$(state_value inprogress sha)" "inprogress.sha"
    : >"$STUB_DIR/calls.log"
    : >"$STUB_DIR/sudo.log"
}

# _tap_restarted_on SHA — после abort в окне остановки: state/maintenance снят, сервисы запущены
# (sudo.log: только три restart и все — при уже снятом флаге: иначе ExecStartPre не дал бы юнитам
# подняться), current = SHA, проверка жизни SHA пройдена.
_tap_restarted_on() {
    local sha=$1
    assert_no_file "$BASE/state/maintenance"
    assert_eq "$(printf 'maintenance=no -n /usr/bin/systemctl %s\n' 'restart cargointer' \
        'restart cargointer-bot' 'restart --no-block cargointer-qcluster')" \
        "$(cat "$STUB_DIR/sudo.log")" "sudo.log: запуск при снятом state/maintenance"
    assert_eq active "$(_tf_sys cargointer)" "cargointer"
    assert_eq active "$(_tf_sys cargointer-bot)" "cargointer-bot"
    assert_eq active "$(_tf_sys cargointer-qcluster)" "cargointer-qcluster"
    assert_grep "$(_ta_log)" "проверка жизни ${sha:0:7}: пройдена"
    assert_link_to "$BASE/current" "$sha"
    assert_link_to "$STATIC_LINK" "$sha"
}

# _tap_still_stopped — окно остановки не тронуто: state/maintenance есть, юниты остановлены,
# ни одной команды sudo.
_tap_still_stopped() {
    assert_file "$BASE/state/maintenance"
    assert_eq inactive "$(_tf_sys cargointer)" "cargointer"
    assert_eq inactive "$(_tf_sys cargointer-bot)" "cargointer-bot"
    assert_eq inactive "$(_tf_sys cargointer-qcluster)" "cargointer-qcluster"
    assert_eq 0 "$(calls_count '^sudo ')" "sudo"
}

# _tap_no_prepared SHA — подготовленного релиза SHA больше нет: ни state/prepared(.plan), ни
# каталога релиза, ни записи git worktree.
_tap_no_prepared() {
    assert_no_file "$BASE/state/prepared"
    assert_no_file "$BASE/state/prepared.plan"
    assert_no_file "$BASE/releases/$1"
    if git -C "$BASE/repo.git" worktree list --porcelain | grep -Fq "releases/$1"; then
        fail "git worktree list всё ещё содержит releases/$1"
    fi
    return 0
}

# _tap_still_prepared SHA — state/prepared(.plan) и релиз SHA на месте.
_tap_still_prepared() {
    assert_eq "$1" "$(state_value prepared sha)" "state/prepared остался"
    assert_file "$BASE/state/prepared.plan"
    assert_file "$BASE/releases/$1/REVISION"
}

# --------------------------------------------------------------------------------------
# abort после prepare
# --------------------------------------------------------------------------------------

t_abortp_after_prepare() {
    local m1 before
    _tap_c0
    m1=$(commit "m1: расширяющая миграция" 'myprofile/migrations/0002_add.py=# добавление поля')
    _tf_prepare "$m1" 0
    assert_grep "$STUB_DIR/applied" '^myprofile\.0002_add$'
    before=$(cat "$STUB_DIR/applied")
    ssh_deploy "$m1 abort"
    _ta_expect 0 aborted
    assert_eq $'step=abort ok\nstep=cleanup ok\nresult=0 aborted' "$(cat "$T/out")" "строки статуса"
    _tap_no_prepared "$m1"
    assert_link_to "$BASE/current" "$C0"
    assert_link_to "$STATIC_LINK" "$C0"
    assert_file "$BASE/releases/$C0/REVISION"
    # Расширяющая миграция, применённая prepare, остаётся (старый код с ней работает).
    assert_eq "$before" "$(cat "$STUB_DIR/applied")" "схема не тронута"
    assert_eq 0 "$(calls_count '^sudo ')" "sudo"
    assert_eq 0 "$(calls_count 'manage\.py migrate')" "migrate"
    assert_eq 0 "$(calls_count '^curl .*/healthz/')" "проверка жизни"
    assert_eq "$C0" "$(cat "$BASE/state/deployed")" "state/deployed"
    assert_grep "$(_ta_log)" "abort: переданный SHA $m1 игнорируется"
    assert_grep "$(_ta_tg_last)" '^✅ '
    assert_grep "$(_ta_tg_last)" "подготовленный релиз ${m1:0:7} отменён"
    _ta_clean_exit
    # Ручной релиз отменён — auto больше не задержан.
    ssh_deploy "$m1 auto"
    _ta_expect 0 deployed "auto после abort"
    assert_link_to "$BASE/current" "$m1"
    return 0
}

t_abortp_third_party_schema_untouched() {
    local m1 before
    _tap_c0
    printf 'django_q.0099_x\n' >"$STUB_DIR/thirdparty"
    m1=$(commit "m1: обновлён пакет" docs/1.txt=1)
    _tf_prepare "$m1" 1
    before=$(cat "$STUB_DIR/applied")
    assert_no_grep "$STUB_DIR/applied" '^django_q\.'
    # SHA по умолчанию — голова main (здесь — подготовленный SHA); abort его игнорирует.
    ssh_deploy "$m1 abort"
    _ta_expect 0 aborted
    assert_eq "$before" "$(cat "$STUB_DIR/applied")" "state applied (схема) не изменился"
    assert_eq 0 "$(calls_count 'manage\.py migrate')" "ни migrate, ни migrate --plan"
    _tap_no_prepared "$m1"
    assert_no_file "$BASE/state/maintenance"
    assert_link_to "$BASE/current" "$C0"
    assert_eq 0 "$(calls_count '^sudo ')" "sudo"
    _ta_clean_exit
    return 0
}

# --------------------------------------------------------------------------------------
# rollback при state/prepared — неявный abort
# --------------------------------------------------------------------------------------

t_abortp_rollback_with_prepared_implicit_abort() {
    local s1 s2
    _tap_c0
    s1=$(commit "s1: выкат" docs/1.txt=1)
    ssh_deploy "$s1 auto"
    _ta_expect 0 deployed "выкат s1"
    s2=$(commit "s2: ручной релиз" docs/2.txt=2)
    _tf_prepare "$s2" 0
    ssh_deploy "$C0 rollback"
    _ta_expect 0 rolled-back-to-target "rollback при prepared"
    assert_eq $'step=fetch ok\nstep=preflight ok\nstep=direction ok\nstep=abort ok\nstep=build ok\nstep=switch ok\nstep=restart ok\nstep=schedules ok\nstep=health ok\nstep=cleanup ok\nresult=0 rolled-back-to-target' \
        "$(cat "$T/out")" "строки статуса"
    _tap_no_prepared "$s2"
    assert_link_to "$BASE/current" "$C0"
    assert_link_to "$STATIC_LINK" "$C0"
    # Неявный abort — без отдельного итога: одно сообщение, в нём строка про отмену.
    assert_eq 1 "$(_tf_tg_new)" "одно сообщение"
    assert_grep "$(_ta_tg_last)" '^✅ '
    assert_grep "$(_ta_tg_last)" "неявный abort: подготовленный релиз ${s2:0:7} отменён"
    _ta_clean_exit
    # auto больше не задержан.
    ssh_deploy "$s2 auto"
    _ta_expect 0 deployed "auto после отката"
    return 0
}

# Релиз с остановкой (сторонняя миграция) провалился после migrate: барьер записан, prepared
# остался. rollback через барьер — отказ ДО неявного abort: prepared и релиз не тронуты.
t_abortp_rollback_with_prepared_respects_barrier() {
    local m1
    _tap_c0
    printf 'django_q.0099_x\n' >"$STUB_DIR/thirdparty"
    m1=$(commit "m1: обновлён пакет" docs/1.txt=1)
    _tf_prepare "$m1" 1
    STUB_HEALTH_DOWN=1 ssh_deploy "$m1 finish"
    _ta_expect 4 critical "finish после migrate"
    assert_eq "$m1" "$(cat "$BASE/state/barriers")" "state/barriers"
    assert_link_to "$BASE/current" "$m1"
    : >"$STUB_DIR/calls.log"
    ssh_deploy "$C0 rollback"
    _ta_expect 2 refused "rollback через барьер"
    assert_eq $'step=fetch ok\nstep=preflight ok\nstep=direction fail\nresult=2 refused' \
        "$(cat "$T/out")" "отказ до неявного abort"
    assert_grep "$(_ta_log)" "барьер ${m1:0:7}"
    _tap_still_prepared "$m1"
    assert_link_to "$BASE/current" "$m1"
    assert_eq 0 "$(calls_count '^(sudo|df) ')" "ни sudo, ни сборки"
    _ta_clean_exit
    return 0
}

# finish со stop провалился после частичного migrate (4, maintenance и prepared остались, барьера
# нет): rollback проходит проверки, но неявный abort по правилам «Провал» — 4, ничего не меняется.
t_abortp_rollback_with_prepared_partial_stop_critical() {
    local s1 d1
    _tap_c0
    s1=$(commit "s1: выкат" docs/1.txt=1)
    ssh_deploy "$s1 auto"
    _ta_expect 0 deployed "выкат s1"
    d1=$(_tf_destructive)
    _tf_prepare "$d1" 1
    STUB_MIGRATE_FAIL_AFTER=1 ssh_deploy "$d1 finish"
    _ta_expect 4 critical "частично применено"
    assert_no_file "$BASE/state/barriers"
    : >"$STUB_DIR/calls.log"
    ssh_deploy "$C0 rollback"
    _ta_expect 4 critical "rollback в окне остановки"
    assert_eq $'step=fetch ok\nstep=preflight ok\nstep=direction ok\nstep=abort fail\nresult=4 critical' \
        "$(cat "$T/out")" "строки статуса"
    _tap_still_stopped
    _tap_still_prepared "$d1"
    assert_link_to "$BASE/current" "$s1"
    assert_eq 0 "$(calls_count '^df ')" "сборки нет"
    assert_grep "$(_ta_tg_last)" '^🛑 КРИТИЧНО: схема частично изменена'
    _ta_clean_exit
    # abort в том же состоянии — те же правила: 4, ничего не меняется.
    : >"$STUB_DIR/calls.log"
    ssh_deploy "$C0 abort"
    _ta_expect 4 critical "abort в окне остановки"
    assert_eq $'step=abort fail\nresult=4 critical' "$(cat "$T/out")" "строки статуса abort"
    _tap_still_stopped
    _tap_still_prepared "$d1"
    assert_link_to "$BASE/current" "$s1"
    _ta_clean_exit
    return 0
}

# --------------------------------------------------------------------------------------
# Прерванный finish со stop
# --------------------------------------------------------------------------------------

t_abortp_kill_while_stopped_follows_rules() {
    local d1 before
    _tap_c0
    d1=$(_tf_destructive)
    _tf_prepare "$d1" 1
    before=$(cat "$STUB_DIR/applied")
    # Убит на migrate до применения (migrate падает, ничего не применив).
    _ta_reset_kills
    STUB_PY_KILL_ON=migrate STUB_MIGRATE_FAIL=1 ssh_deploy "$d1 finish"
    _tap_kill_finish "$d1" migrate "убит на migrate до применения"
    assert_eq "$before" "$(cat "$STUB_DIR/applied")" "applied не изменился"
    _tap_still_stopped
    ssh_deploy "$C0 abort"
    _ta_expect 0 aborted "ничего не применено"
    assert_eq $'step=abort ok\nstep=restart ok\nstep=health ok\nresult=0 aborted' "$(cat "$T/out")" "строки статуса"
    assert_eq 1 "$(calls_count 'manage\.py migrate --plan$')" "решение — по migrate --plan"
    assert_eq 0 "$(calls_count 'manage\.py migrate --noinput')" "migrate"
    _tap_restarted_on "$C0"
    # Как провал finish до переключения: prepared остаётся (повторить finish или abort).
    _tap_still_prepared "$d1"
    assert_eq "$C0" "$(cat "$BASE/state/deployed")" "state/deployed"
    assert_grep "$(_ta_tg_last)" '^✅ '
    _ta_clean_exit

    # Убит после частичного применения: 4, флаг и prepared остаются.
    _ta_reset_kills
    STUB_PY_KILL_ON=migrate STUB_MIGRATE_FAIL_AFTER=1 ssh_deploy "$d1 finish"
    _tap_kill_finish "$d1" migrate "убит после частичного применения"
    assert_grep "$STUB_DIR/applied" '^myprofile\.0002_add$'
    assert_no_grep "$STUB_DIR/applied" '^myprofile\.0003_rm$'
    ssh_deploy "$C0 abort"
    _ta_expect 4 critical "частично применено"
    assert_eq $'step=abort fail\nresult=4 critical' "$(cat "$T/out")" "строки статуса"
    _tap_still_stopped
    _tap_still_prepared "$d1"
    assert_link_to "$BASE/current" "$C0"
    assert_eq "$(state_value maintenance sha)" "$d1" "maintenance.sha"
    assert_grep "$(_ta_tg_last)" '^🛑 КРИТИЧНО: схема частично изменена, сервисы остановлены'
    # Решение плана 6: итог 4 удаляет inprogress — иначе обёртка отказывала бы finish, который
    # сообщение предлагает довести. Остаются prepared и maintenance; повторный abort (уже abort
    # подготовленного в окне остановки) — то же решение.
    _ta_clean_exit
    : >"$STUB_DIR/calls.log"
    ssh_deploy "$C0 abort"
    _ta_expect 4 critical "повторный abort"
    _tap_still_stopped
    _tap_still_prepared "$d1"
    _ta_clean_exit
    return 0
}

# Окно остановки подготовленного релиза без inprogress (finish → 4: migrate упал, migrate --plan не
# получен). abort снимает флаг и убит на запуске старого кода; повторный abort видит уже без флага
# свой прежний шаг restart и всё равно запускает сервисы и проверяет жизнь, а не просто удаляет prepared.
t_abortp_interrupted_stop_window_abort_converges() {
    local d1
    _tap_c0
    d1=$(_tf_destructive)
    _tf_prepare "$d1" 1
    STUB_MIGRATE_FAIL=1 STUB_PLAN_FAIL=1 ssh_deploy "$d1 finish"
    _ta_expect 4 critical "finish: migrate и migrate --plan упали"
    assert_no_file "$BASE/state/inprogress"
    : >"$STUB_DIR/calls.log"
    _tap_still_stopped
    _ta_reset_kills
    STUB_SUDO_KILL_ON='restart cargointer$' ssh_deploy "$C0 abort"
    _ta_expect 4 executor-died "abort убит на запуске старого кода"
    assert_eq abort "$(state_value inprogress mode)" "inprogress.mode"
    assert_eq restart "$(state_value inprogress step)" "inprogress.step"
    assert_eq prepare "$(state_value inprogress aborting_mode)" "aborting_mode"
    assert_no_file "$BASE/state/maintenance"
    assert_eq inactive "$(_tf_sys cargointer-bot)" "cargointer-bot не запущен"
    : >"$STUB_DIR/calls.log"
    : >"$STUB_DIR/sudo.log"
    ssh_deploy "$C0 abort"
    _ta_expect 0 aborted "повторный abort"
    assert_eq $'step=abort ok\nstep=restart ok\nstep=health ok\nstep=cleanup ok\nresult=0 aborted' \
        "$(cat "$T/out")" "строки статуса"
    assert_eq 1 "$(calls_count '^curl .*/healthz/')" "проверка жизни"
    _tap_restarted_on "$C0"
    _tap_no_prepared "$d1"
    _ta_clean_exit
    return 0
}

# Прерванный finish со stop, ничего не применено, но план перед abort не получен (БД недоступна):
# «неизвестно, что применено» — 4, окно остановки не тронуто.
t_abortp_stop_window_plan_failure_unknown_critical() {
    local d1
    _tap_c0
    d1=$(_tf_destructive)
    _tf_prepare "$d1" 1
    _ta_reset_kills
    STUB_PY_KILL_ON=migrate STUB_MIGRATE_FAIL=1 ssh_deploy "$d1 finish"
    _tap_kill_finish "$d1" migrate "убит на migrate до применения"
    STUB_PLAN_FAIL=1 ssh_deploy "$C0 abort"
    _ta_expect 4 critical "план не получен"
    assert_eq $'step=abort fail\nresult=4 critical' "$(cat "$T/out")" "строки статуса"
    assert_eq 1 "$(calls_count 'manage\.py migrate --plan$')" "migrate --plan"
    _tap_still_stopped
    _tap_still_prepared "$d1"
    assert_link_to "$BASE/current" "$C0"
    assert_grep "$(_ta_tg_last)" '^🛑 КРИТИЧНО: не удалось определить, применены ли миграции'
    _ta_clean_exit
    return 0
}

# Перезагрузка посреди finish со stop: исполнитель убит при остановленных сервисах; systemd после
# загрузки поднимает юниты — ExecStartPre отказывает (state/maintenance), юнит failed;
# --boot-check только сообщает (ни БД, ни venv-python, ни sudo); abort решает по плану миграций.
t_abortp_reboot_mid_finish_stop() {
    local d1 u n0 msg
    _tap_c0
    d1=$(_tf_destructive)
    _tf_prepare "$d1" 1
    _ta_reset_kills
    STUB_SUDO_KILL_ON='stop cargointer-bot$' ssh_deploy "$d1 finish"
    _tap_kill_finish "$d1" stop-services "убит при остановленных сервисах"
    assert_file "$BASE/state/maintenance"
    assert_eq inactive "$(_tf_sys cargointer-bot)" "cargointer-bot остановлен"
    # «Перезагрузка»: попытки поднять юниты при state/maintenance.
    for u in cargointer cargointer-bot; do
        if sudo -n /usr/bin/systemctl restart "$u" >/dev/null 2>&1; then
            fail "юнит $u поднялся при state/maintenance"
        fi
        assert_eq failed "$(_tf_sys "$u")" "$u после загрузки"
    done
    : >"$STUB_DIR/calls.log"
    : >"$STUB_DIR/sudo.log"
    n0=$(tg_count)
    local_deploy --boot-check
    assert_code 0 "--boot-check"
    assert_eq '' "$(cat "$T/out")$(cat "$T/err")" "вывод --boot-check"
    assert_eq "$((n0 + 1))" "$(tg_count)" "одно сообщение --boot-check"
    msg="$STUB_DIR/tg/$((n0 + 1)).txt"
    assert_grep "$msg" "выкат $d1 прерван перезагрузкой на шаге stop-services"
    assert_grep "$msg" 'сервисы не запущены \(окно остановки\); abort разберёт, применены ли миграции'
    assert_eq 0 "$(calls_count '^(venv-python|psql|pg_dump|sudo) ')" "ни БД, ни venv-python, ни sudo"
    assert_eq 0 "$(calls_count '^systemctl .*(stop|restart|start)')" "ничего не запускает"
    assert_file "$BASE/state/maintenance"
    assert_file "$BASE/state/inprogress"
    # abort: план показывает, что ничего не применено — флаг снят, старый код запущен.
    ssh_deploy "$d1 abort"
    _ta_expect 0 aborted "abort после перезагрузки"
    assert_eq 1 "$(calls_count 'manage\.py migrate --plan$')" "решение — по migrate --plan"
    _tap_restarted_on "$C0"
    _tap_still_prepared "$d1"
    _ta_clean_exit
    return 0
}

# Убит при запуске старого кода после провала finish со stop (inprogress.step=rollback — путь
# «ничего не применено», а не автооткат): флаг ещё стоит (убит сразу после записи шага) — abort
# по prepared.stop выбирает правила «Провал» и снимает state/maintenance ДО перезапуска.
t_abortp_finish_stop_killed_restarting_old() {
    local d1
    _tap_c0
    d1=$(_tf_destructive)
    _tf_prepare "$d1" 1
    _ta_reset_kills
    STUB_PGDUMP_FAIL=1 STUB_SUDO_KILL_ON='restart cargointer$' ssh_deploy "$d1 finish"
    _tap_kill_finish "$d1" rollback "убит при запуске на старом коде"
    # Состояние «убит сразу после записи шага rollback»: флаг стоит, сервисы остановлены.
    printf 'sha=%s\nrunid=%s\n' "$d1" 20261215000000-abcdef >"$BASE/state/maintenance"
    printf 'inactive\n' >"$STUB_DIR/sys/cargointer"
    ssh_deploy "$C0 abort"
    _ta_expect 0 aborted
    assert_eq $'step=abort ok\nstep=restart ok\nstep=health ok\nresult=0 aborted' "$(cat "$T/out")" "строки статуса"
    _tap_restarted_on "$C0"
    _tap_still_prepared "$d1"
    assert_eq 0 "$(calls_count '^systemctl show -p NRestarts')" "переключения не было"
    _ta_clean_exit
    return 0
}

# finish со stop убит после переключения (миграции применены): abort не откатывает — 4, всё как есть.
t_abortp_finish_stop_killed_after_switch_critical() {
    local d1
    _tap_c0
    d1=$(_tf_destructive)
    _tf_prepare "$d1" 1
    _ta_reset_kills
    STUB_SUDO_KILL_ON='restart cargointer-bot' ssh_deploy "$d1 finish"
    _tap_kill_finish "$d1" restart "убит после переключения"
    assert_eq "$d1" "$(cat "$BASE/state/barriers")" "state/barriers"
    ssh_deploy "$C0 abort"
    _ta_expect 4 critical
    assert_eq $'step=abort fail\nresult=4 critical' "$(cat "$T/out")" "строки статуса"
    assert_link_to "$BASE/current" "$d1"
    assert_eq 0 "$(calls_count '^sudo ')" "sudo"
    _tap_still_prepared "$d1"
    assert_grep "$(_ta_tg_last)" '^🛑 КРИТИЧНО: релиз с остановкой'
    # Решение плана 6: итог 4 удаляет inprogress (барьер уже записан, prepared держит auto).
    _ta_clean_exit
    assert_grep "$(_ta_tg_last)" 'SETUP\.txt'
    return 0
}

# --------------------------------------------------------------------------------------
# Прерванный finish без остановки
# --------------------------------------------------------------------------------------

t_abortp_finish_nostop_killed_after_switch_returns() {
    local s1
    _tap_c0
    s1=$(commit "s1: ручной релиз" docs/1.txt=1)
    _tf_prepare "$s1" 0
    _ta_reset_kills
    STUB_SUDO_KILL_ON='restart cargointer-bot' ssh_deploy "$s1 finish"
    _tap_kill_finish "$s1" restart "убит после переключения"
    assert_link_to "$BASE/current" "$s1"
    ssh_deploy "$s1 abort"
    _ta_expect 0 aborted
    assert_eq $'step=abort ok\nstep=switch ok\nstep=restart ok\nstep=health ok\nstep=cleanup ok\nresult=0 aborted' \
        "$(cat "$T/out")" "строки статуса"
    assert_link_to "$BASE/current" "$C0"
    assert_link_to "$STATIC_LINK" "$C0"
    assert_grep "$(_ta_log)" "проверка жизни ${C0:0:7}: пройдена"
    assert_eq 3 "$(calls_count '^sudo -n /usr/bin/systemctl restart ')" "перезапуск"
    # Возврат к состоянию «подготовлен»: prepared и релиз остаются.
    _tap_still_prepared "$s1"
    assert_eq "$C0" "$(cat "$BASE/state/deployed")" "state/deployed"
    _ta_clean_exit
    # Второй abort отменяет и подготовленный релиз.
    ssh_deploy "$s1 abort"
    _ta_expect 0 aborted "abort подготовленного"
    _tap_no_prepared "$s1"
    assert_link_to "$BASE/current" "$C0"
    _ta_clean_exit
    return 0
}

# --------------------------------------------------------------------------------------
# Исполнитель abort и прерванный prepare
# --------------------------------------------------------------------------------------

t_abortp_executor_from_prepared() {
    local x y
    _tap_c0
    x=$(_ta_marker_commit X "x: исполнитель X")
    ssh_deploy "$x prepare"
    _ta_expect 6 prepared "prepare X"
    assert_eq "$x" "$(state_value prepared executor_sha)" "prepared.executor_sha"
    y=$(_ta_marker_commit Y "y: исполнитель Y")
    : >"$(_ta_log)"
    ssh_deploy "$y abort"
    _ta_expect 0 aborted "abort подготовленного X"
    assert_grep "$(_ta_log)" "deploy\\[[0-9a-f-]+\\]: executor-marker X\$"
    assert_no_grep "$(_ta_log)" 'executor-marker Y'
    _tap_no_prepared "$x"
    assert_link_to "$BASE/current" "$C0"
    _ta_clean_exit
    return 0
}

t_abortp_interrupted_prepare_cleans_up() {
    local m1 m2
    _tap_c0
    m1=$(commit "m1: миграция" 'myprofile/migrations/0002_add.py=# добавление поля')
    # TERM во время migrate: шаг дорабатывает, state/prepared записывается, а итог — interrupted:
    # остаются и inprogress (mode=prepare), и prepared.
    _ta_reset_kills
    STUB_PY_KILL_ON='migrate --noinput' STUB_PY_SIGNAL=TERM ssh_deploy "$m1 prepare"
    _ta_expect 4 interrupted "prepare прерван TERM"
    assert_eq prepare "$(state_value inprogress mode)" "inprogress.mode"
    assert_eq "$m1" "$(state_value prepared sha)" "state/prepared записан"
    : >"$STUB_DIR/calls.log"
    ssh_deploy "$m1 abort"
    _ta_expect 0 aborted "abort прерванного prepare"
    assert_eq $'step=abort ok\nstep=cleanup ok\nresult=0 aborted' "$(cat "$T/out")" "строки статуса"
    _tap_no_prepared "$m1"
    assert_link_to "$BASE/current" "$C0"
    assert_eq 0 "$(calls_count '^sudo ')" "sudo"
    _ta_clean_exit

    # prepare убит на сборке (state/prepared не записан): удаляется собранный релиз.
    m2=$(commit "m2: обычный" docs/2.txt=2)
    _ta_reset_kills
    STUB_PY_KILL_ON='^check ' ssh_deploy "$m2 prepare"
    _ta_expect 4 executor-died "prepare убит на сборке"
    assert_eq build "$(state_value inprogress step)" "inprogress.step"
    assert_no_file "$BASE/state/prepared"
    assert_file "$BASE/releases/$m2"
    ssh_deploy "$m2 abort"
    _ta_expect 0 aborted "abort prepare, убитого на сборке"
    _tap_no_prepared "$m2"
    assert_link_to "$BASE/current" "$C0"
    _ta_clean_exit
    return 0
}

# --------------------------------------------------------------------------------------
# Барьер: прерванный rollback, не прошедший свои проверки, abort не доводит
# --------------------------------------------------------------------------------------

t_abortp_interrupted_rollback_before_checks_not_completed() {
    local m1
    _tap_c0
    printf 'django_q.0099_x\n' >"$STUB_DIR/thirdparty"
    m1=$(commit "m1: обновлён пакет" docs/1.txt=1)
    _tf_prepare "$m1" 1
    ssh_deploy "$m1 finish"
    _ta_expect 0 finished "релиз с остановкой"
    assert_eq "$m1" "$(cat "$BASE/state/barriers")" "state/barriers"
    # rollback на C0 (через барьер) убит до проверки направления.
    printf 'pid=1\nsha=%s\nprevious=%s\nmode=rollback\nstep=direction\nexecutor_sha=%s\nrunid=20261215000000-abcdef\n' \
        "$C0" "$m1" "$m1" >"$BASE/state/inprogress"
    : >"$STUB_DIR/calls.log"
    ssh_deploy "$m1 abort"
    _ta_expect 0 aborted
    assert_eq $'step=abort ok\nstep=cleanup ok\nresult=0 aborted' "$(cat "$T/out")" "строки статуса"
    assert_link_to "$BASE/current" "$m1"
    assert_eq 0 "$(calls_count '^(sudo|df) ')" "ни сборки, ни перезапуска"
    assert_grep "$(_ta_log)" 'не доводится'
    _ta_clean_exit
    return 0
}
