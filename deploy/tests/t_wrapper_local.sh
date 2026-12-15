#!/usr/bin/env bash
# Тесты локальных режимов обёртки (Задача 8): --boot-check и --qcluster-check <runid>.
# Раннер: bash deploy/tests/test_deploy.sh 'boot_check|qcheck'

readonly _TL_SHA=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
readonly _TL_RUNID=20261215120000-abc123

_tl_log() {
    printf '%s\n' "$BASE/shared/logs/deploy.log"
}

# _tl_clean_run — вывод последнего запуска пуст (режимы не печатают даже строк статуса).
_tl_assert_silent() {
    [[ ! -s $T/out ]] || fail "stdout не пуст: $(_short "$T/out")"
    [[ ! -s $T/err ]] || fail "stderr не пуст: $(_short "$T/err")"
}

_tl_inprogress() {
    printf 'pid=1\nsha=%s\nprevious=%s\nmode=auto\nstep=%s\nexecutor_sha=%s\nrunid=%s\n' \
        "$_TL_SHA" "$_TL_SHA" "${1:-migrate}" "$_TL_SHA" "$_TL_RUNID" >"$BASE/state/inprogress"
}

# --------------------------------------------------------------------------------------
# --boot-check
# --------------------------------------------------------------------------------------

t_boot_check_reports_interrupted() {
    _tl_inprogress migrate
    local_deploy --boot-check
    assert_code 0
    _tl_assert_silent
    assert_eq 1 "$(tg_count)"
    assert_grep "$STUB_DIR/tg/1.txt" "выкат $_TL_SHA прерван перезагрузкой на шаге migrate; выполните Run workflow с mode=abort \(sha не важен\)"
    assert_no_grep "$STUB_DIR/tg/1.txt" 'сервисы не запущены'
    assert_file "$BASE/state/inprogress"
    return 0
}

t_boot_check_retries_on_network_failure() {
    _tl_inprogress build
    STUB_TG_FAIL_FIRST=3 local_deploy --boot-check
    assert_code 0
    _tl_assert_silent
    assert_eq 4 "$(calls_count '^curl ')" "3 сбоя и успешная 4-я отправка"
    assert_eq 1 "$(tg_count)"
    return 0
}

t_boot_check_gives_up_after_retry_count() {
    _tl_inprogress build
    conf_set BOOT_RETRY_COUNT 3
    STUB_TG_FAIL=1 local_deploy --boot-check
    assert_code 0
    _tl_assert_silent
    assert_eq 3 "$(calls_count '^curl ')"
    assert_eq 0 "$(tg_count)"
    return 0
}

t_boot_check_maintenance_only_reports() {
    _tl_inprogress stop-services
    printf 'sha=%s\nrunid=%s\n' "$_TL_SHA" "$_TL_RUNID" >"$BASE/state/maintenance"
    local_deploy --boot-check
    assert_code 0
    _tl_assert_silent
    assert_eq 1 "$(tg_count)"
    assert_grep "$STUB_DIR/tg/1.txt" 'прерван перезагрузкой на шаге stop-services'
    assert_grep "$STUB_DIR/tg/1.txt" 'сервисы не запущены \(окно остановки\); abort разберёт, применены ли миграции'
    assert_eq 0 "$(calls_count '^(venv-python|psql|sudo|pg_dump) ')" "ни БД, ни sudo"
    assert_eq 0 "$(calls_count '^systemctl .*(stop|restart|start)')" "ничего не останавливает"
    assert_file "$BASE/state/maintenance"
    return 0
}

t_boot_check_silent_when_clean() {
    local_deploy --boot-check
    assert_code 0
    _tl_assert_silent
    assert_eq 0 "$(tg_count)"
    assert_eq 0 "$(calls_count '^curl ')"
    return 0
}

t_boot_check_silent_when_lock_held() {
    _tl_inprogress build
    exec 8>>"$BASE/state/lock"
    flock -n 8 || fail "не удалось взять блокировку теста"
    local_deploy --boot-check
    assert_code 0
    exec 8>&-
    _tl_assert_silent
    assert_eq 0 "$(tg_count)" "выкат идёт — не сообщаем"
    return 0
}

# --------------------------------------------------------------------------------------
# --qcluster-check
# --------------------------------------------------------------------------------------

# _tl_qcheck_world [ключ=значение…] — релиз current с .venv/bin/python (стаб), qcheck-файл,
# /proc/uptime-заглушка (now_mono = 5000 с), qcluster: active, NRestarts 0,
# ActiveEnterTimestampMonotonic 4000000000 (4000 с), переключение на 3000000000.
_tl_qcheck_world() {
    local rel=$BASE/releases/$_TL_SHA
    mkdir -p "$rel/.venv/bin" || fail "mkdir релиза"
    cp "$T/bin/venv-python" "$rel/.venv/bin/python" || fail "копирование venv-python"
    chmod +x "$rel/.venv/bin/python"
    printf '# manage.py\n' >"$rel/manage.py"
    ln -sfn "releases/$_TL_SHA" "$BASE/current" || fail "ссылка current"
    printf '5000.00 9999.00\n' >"$T/uptime"
    conf_set PROC_UPTIME "$T/uptime"
    printf 'sha=%s\nswitched_mono_us=3000000000\nnrestarts=0\n' "$_TL_SHA" >"$BASE/state/qcheck.$_TL_RUNID"
    printf 'active\n' >"$STUB_DIR/sys/cargointer-qcluster"
    printf '0\n' >"$STUB_DIR/sys/cargointer-qcluster.NRestarts"
    printf '4000000000\n' >"$STUB_DIR/sys/cargointer-qcluster.ActiveEnterTimestampMonotonic"
    printf 'yes\n' >"$STUB_DIR/shell.default"
}

_tl_qcheck() {
    local_deploy --qcluster-check "$_TL_RUNID"
}

t_qcheck_ok_is_silent() {
    _tl_qcheck_world
    _tl_qcheck
    assert_code 0
    _tl_assert_silent
    assert_eq 0 "$(tg_count)"
    assert_no_file "$BASE/state/qcheck.$_TL_RUNID"
    assert_eq 1 "$(calls_count 'manage\.py shell')"
    return 0
}

t_qcheck_inactive_reports() {
    _tl_qcheck_world
    printf 'failed\n' >"$STUB_DIR/sys/cargointer-qcluster"
    _tl_qcheck
    assert_code 0
    _tl_assert_silent
    assert_eq 1 "$(tg_count)"
    assert_grep "$STUB_DIR/tg/1.txt" "^⚠️ фоновые задачи не работают после выката $_TL_SHA"
    assert_grep "$STUB_DIR/tg/1.txt" 'не active'
    assert_no_file "$BASE/state/qcheck.$_TL_RUNID"
    return 0
}

t_qcheck_nrestarts_grew_reports() {
    _tl_qcheck_world
    printf '2\n' >"$STUB_DIR/sys/cargointer-qcluster.NRestarts"
    _tl_qcheck
    assert_code 0
    _tl_assert_silent
    assert_eq 1 "$(tg_count)"
    assert_grep "$STUB_DIR/tg/1.txt" 'NRestarts вырос'
    return 0
}

t_qcheck_old_process_tasks_not_counted() {
    _tl_qcheck_world
    # Юнит active, но запущен ДО переключения: задачи доделывающего старого процесса не в счёт.
    printf '2000000000\n' >"$STUB_DIR/sys/cargointer-qcluster.ActiveEnterTimestampMonotonic"
    _tl_qcheck
    assert_code 0
    _tl_assert_silent
    assert_eq 1 "$(tg_count)"
    assert_grep "$STUB_DIR/tg/1.txt" "фоновые задачи не работают после выката $_TL_SHA"
    assert_grep "$STUB_DIR/tg/1.txt" 'новый процесс qcluster не стартовал'
    return 0
}

t_qcheck_threshold_from_active_enter() {
    local code thr now
    _tl_qcheck_world
    now=$(date +%s)
    _tl_qcheck
    assert_code 0
    assert_eq 0 "$(tg_count)"
    code=$(<"$STUB_DIR/shell.1.code")
    thr=$(grep -Eo '[0-9]{9,}' <<<"$code" | head -n 1)
    [[ -n $thr ]] || fail "в коде shell нет порога: $code"
    # now_mono 5000 с, ActiveEnter 4000 с → процесс стартовал 1000 с назад.
    (( thr >= now - 1000 - 10 && thr <= now - 1000 + 10 )) ||
        fail "порог $thr не ≈ now-1000 ($((now - 1000)))"
    [[ $code == *django_q.models* && $code == *started__gte* ]] || fail "код shell: $code"
    return 0
}

t_qcheck_no_new_tasks_reports() {
    _tl_qcheck_world
    printf 'no\n' >"$STUB_DIR/shell.default"
    _tl_qcheck
    assert_code 0
    _tl_assert_silent
    assert_eq 1 "$(tg_count)"
    assert_grep "$STUB_DIR/tg/1.txt" 'нет задач django-q'
    assert_no_file "$BASE/state/qcheck.$_TL_RUNID"
    return 0
}

t_qcheck_shell_gets_settings_module() {
    _tl_qcheck_world
    _tl_qcheck
    assert_code 0
    assert_grep "$STUB_DIR/calls.log" "^venv-python DSM=cargo\\.settings cwd=.*(current|releases/$_TL_SHA) manage\\.py shell -c "
    return 0
}

t_qcheck_missing_file_is_noop() {
    _tl_qcheck_world
    rm -f "$BASE/state/qcheck.$_TL_RUNID"
    _tl_qcheck
    assert_code 0
    _tl_assert_silent
    assert_eq 0 "$(tg_count)"
    assert_eq 0 "$(calls_count '^venv-python ')"
    return 0
}
