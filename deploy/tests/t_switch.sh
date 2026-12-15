#!/usr/bin/env bash
# Тесты переключения (Задача 12, спека «Исполнитель», шаги 8–10, «Провал»): атомарные ссылки
# current и STATIC_LINK, перезапуск через sudo (qcluster — только --no-block), проверка жизни
# через `curl --resolve`, автооткат, успех (state/deployed, хранение, таймер проверки qcluster,
# Telegram), режим rollback (без миграций, проверка расписаний в целевом релизе).
# Раннер: bash deploy/tests/test_deploy.sh 'switch_|cyrillic'

# --------------------------------------------------------------------------------------
# Помощники (префикс _ts_)
# --------------------------------------------------------------------------------------

_ts_log() {
    printf '%s\n' "$BASE/shared/logs/deploy.log"
}

# _ts_expect CODE WORD [ОПИСАНИЕ] — код и итоговая строка последнего запуска обёртки.
_ts_expect() {
    local rc
    rc=$(cat "$T/code")
    [[ $rc == "$1" ]] ||
        fail "код выхода $rc, ожидался $1${3:+ ($3)}; out: $(_short "$T/out"); журнал: $(tail -n 12 "$(_ts_log)" | tr '\n' '|')"
    assert_eq "result=$1 $2" "$(tail -n 1 "$T/out")" "итог${3:+ ($3)}"
    assert_only_status_lines "$T/out"
    assert_eq '' "$(cat "$T/err")" "stderr${3:+ ($3)}"
}

# _ts_tg_all — все сообщения Telegram теста одним файлом; печатает путь.
_ts_tg_all() {
    local f
    : >"$T/tg-all"
    for f in "$STUB_DIR"/tg/*.txt; do
        if [[ -f $f ]]; then cat "$f" >>"$T/tg-all"; fi
    done
    printf '%s\n' "$T/tg-all"
}

# _ts_tg_last — путь последнего сообщения Telegram.
_ts_tg_last() {
    printf '%s\n' "$STUB_DIR/tg/$(tg_count).txt"
}

# _ts_runid — runid последнего запуска исполнителя (по вызову systemd-run обёртки).
_ts_runid() {
    sed -n 's/^systemd-run .*--unit=cargointer-deploy-\([0-9]\{14\}-[0-9a-f]\{6\}\) .*/\1/p' \
        "$STUB_DIR/calls.log" | tail -n 1
}

# _ts_line ERE — номер первой строки calls.log по ERE (нет — пусто).
_ts_line() {
    grep -En -m 1 -- "$1" "$STUB_DIR/calls.log" | cut -d: -f1
}

# _ts_before ERE1 ERE2 ОПИСАНИЕ — первая строка по ERE1 раньше первой по ERE2 (обе есть).
_ts_before() {
    local a b
    a=$(_ts_line "$1")
    b=$(_ts_line "$2")
    [[ -n $a && -n $b ]] || fail "$3: нет вызова ($1: «$a», $2: «$b»)"
    ((a < b)) || fail "$3: «$1» (строка $a) не раньше «$2» (строка $b)"
}

# _ts_clean_exit — после итога (не interrupted): inprogress удалён, run/ пуст, блокировка свободна.
_ts_clean_exit() {
    local left
    assert_no_file "$BASE/state/inprogress"
    left=$(find "$BASE/state/run" -mindepth 1 -maxdepth 1 2>/dev/null | head -n 1)
    assert_eq '' "$left" "state/run/<runid> удалён"
    flock -n "$BASE/state/lock" true || fail "блокировка state/lock не освобождена"
}

# _ts_c0 — C0 в main и current = C0 (переход через --bootstrap: venv, статика, ссылки).
_ts_c0() {
    C0=$(commit_c0)
    install_current "$C0"
    TG0=$(tg_count)
}

# _ts_tg_new — число сообщений Telegram после фикстуры (_ts_c0: bootstrap тоже сообщает).
_ts_tg_new() {
    printf '%s\n' "$(($(tg_count) - TG0))"
}

# _ts_env_set NAME [VALUE] — заменить строку NAME= в shared/.env (без VALUE — удалить).
_ts_env_set() {
    local f="$BASE/shared/.env"
    { grep -Ev "^$1=" "$f" || true; if (($# > 1)); then printf '%s=%s\n' "$1" "$2"; fi; } >"$f.tmp" ||
        fail "_ts_env_set $1"
    mv "$f.tmp" "$f" || fail "_ts_env_set $1: mv"
}

# _ts_restarts — число перезапусков cargointer (sudo).
_ts_restarts() {
    calls_count '^sudo -n /usr/bin/systemctl restart cargointer$'
}

readonly _TS_SUDO3='sudo -n /usr/bin/systemctl restart cargointer
sudo -n /usr/bin/systemctl restart cargointer-bot
sudo -n /usr/bin/systemctl restart --no-block cargointer-qcluster'

readonly _TS_OK_AUTO=$'step=fetch ok\nstep=preflight ok\nstep=direction ok\nstep=hold ok\nstep=build ok\nstep=check-migrations ok\nstep=plan ok\nstep=backup skip\nstep=migrate skip\nstep=switch ok\nstep=restart ok\nstep=schedules ok\nstep=health ok\nstep=cleanup ok\nresult=0 deployed'

# --------------------------------------------------------------------------------------
# Успех
# --------------------------------------------------------------------------------------

t_switch_auto_success() {
    local s1 rel runid qf
    _ts_c0
    s1=$(commit "s1: новая страница" docs/1.txt=1)
    rel=$BASE/releases/$s1
    # Момент переключения — по /proc/uptime (ключ PROC_UPTIME, как в обёртке).
    printf '1234.50 99.00\n' >"$T/uptime"
    conf_set PROC_UPTIME "$T/uptime"
    printf '3\n' >"$STUB_DIR/sys/cargointer-qcluster.NRestarts"
    ssh_deploy "$s1 auto"
    _ts_expect 0 deployed
    assert_eq "$_TS_OK_AUTO" "$(cat "$T/out")" "строки статуса"
    # Ссылки: current — относительная, статика — абсолютная, обе на новый релиз.
    assert_eq "releases/$s1" "$(readlink "$BASE/current")" "current"
    assert_eq "$rel/static" "$(readlink "$STATIC_LINK")" "STATIC_LINK"
    assert_link_to "$BASE/current" "$s1"
    assert_link_to "$STATIC_LINK" "$s1"
    assert_no_file "$BASE/current.tmp"
    assert_no_file "$STATIC_LINK.tmp"
    # Перезапуск: ровно три команды sudo, в этом порядке; блокирующего qcluster нет.
    assert_eq "$_TS_SUDO3" "$(grep '^sudo ' "$STUB_DIR/calls.log")" "вызовы sudo"
    assert_no_grep "$STUB_DIR/calls.log" '^DENIED '
    # setup_background_schedules — из нового релиза, после перезапуска; затем проверка жизни.
    assert_eq 1 "$(calls_count "^venv-python DSM=cargo\\.settings cwd=$rel $rel/manage\\.py setup_background_schedules\$")" \
        "setup_background_schedules нового релиза"
    _ts_before '^sudo .*restart --no-block cargointer-qcluster$' 'manage\.py setup_background_schedules' \
        "перезапуск раньше расписаний"
    _ts_before 'manage\.py setup_background_schedules' '^curl .*/healthz/' "расписания раньше проверки жизни"
    _ts_before '^curl .*/healthz/' '^curl .*/static/admin/css/base\.css' "healthz раньше статики"
    assert_grep "$STUB_DIR/calls.log" '^curl -sS --max-time 5 --resolve cargointer\.kz:443:127\.0\.0\.1 .*https://cargointer\.kz/healthz/'
    assert_grep "$STUB_DIR/calls.log" '^systemctl is-active cargointer cargointer-bot$'
    # state/deployed, файл qcheck и отложенная проверка qcluster.
    assert_eq "$C0"$'\n'"$s1" "$(cat "$BASE/state/deployed")" "state/deployed"
    runid=$(_ts_runid)
    [[ -n $runid ]] || fail "runid не найден"
    qf=$BASE/state/qcheck.$runid
    assert_file "$qf"
    assert_eq "$s1" "$(state_value "qcheck.$runid" sha)" "qcheck: sha"
    assert_eq 1234500000 "$(state_value "qcheck.$runid" switched_mono_us)" "qcheck: switched_mono_us"
    assert_eq 3 "$(state_value "qcheck.$runid" nrestarts)" "qcheck: nrestarts"
    assert_grep "$STUB_DIR/calls.log" \
        "^systemd-run XDG_RUNTIME_DIR=/run/user/[0-9]+ --user --collect --on-active=55m --unit=cargointer-qcheck-$runid .*/bin/bash $WRAPPER --qcluster-check $runid\$"
    assert_file "$STUB_DIR/units/cargointer-qcheck-$runid.timer"
    # Telegram: одно сообщение «✅» с версией, SHA, коммитами и состоянием qcluster.
    assert_eq 1 "$(_ts_tg_new)" "сообщений Telegram"
    assert_grep "$(_ts_tg_last)" '^✅ '
    assert_grep "$(_ts_tg_last)" 'версия 9\.9\.0'
    assert_grep "$(_ts_tg_last)" "${s1:0:7}"
    assert_grep "$(_ts_tg_last)" '^• s1: новая страница$'
    assert_grep "$(_ts_tg_last)" 'cargointer-qcluster: active'
    assert_no_grep "$(_ts_tg_last)" 'обёртка на сервере устарела'
    assert_eq 0 "$(calls_count '^(pg_dump|psql) ')" "бэкап при пустом плане"
    _ts_clean_exit
    return 0
}

# Файл qcheck.<runid> пишется в формате, который разбирает обёртка (--qcluster-check).
t_switch_qcheck_file_read_by_wrapper() {
    local s1
    _ts_c0
    s1=$(commit "s1" docs/1.txt=1)
    printf 'yes\n' >"$STUB_DIR/shell.default"
    # Момент переключения — 1 с от загрузки (PROC_UPTIME), перезапуск qcluster стаб sudo отмечает
    # настоящим /proc/uptime: новый процесс заведомо «после переключения».
    printf '1.00 1.00\n' >"$T/uptime"
    conf_set PROC_UPTIME "$T/uptime"
    STUB_RUN_TIMERS=1 ssh_deploy "$s1 auto"
    _ts_expect 0 deployed
    assert_eq 1 "$(calls_count '^venv-python .*manage\.py shell -c ')" "запрос задач django-q из current"
    # Новый процесс qcluster (перезапуск после переключения), NRestarts не вырос, задачи есть —
    # проверка молчит и удаляет свой файл.
    assert_eq 1 "$(_ts_tg_new)" "только сообщение об успехе"
    assert_no_grep "$(_ts_tg_all)" 'фоновые задачи не работают'
    assert_eq '' "$(find "$BASE/state" -maxdepth 1 -name 'qcheck.*')" "qcheck удалён проверкой"
    assert_grep "$(_ts_log)" 'qcluster работает после выката'
    return 0
}

t_switch_venv_reused_across_deploys() {
    local s1 s2
    _ts_c0
    s1=$(commit "s1" docs/1.txt=1)
    ssh_deploy "$s1 auto"
    _ts_expect 0 deployed "первый"
    s2=$(commit "s2" docs/2.txt=2)
    ssh_deploy "$s2 auto"
    _ts_expect 0 deployed "второй"
    assert_eq 1 "$(cat "$STUB_DIR/calls.setup.log" "$STUB_DIR/calls.log" | grep -c '^python3 -m venv ')" \
        "venv создан один раз"
    assert_eq 1 "$(find "$BASE/venvs" -mindepth 1 -maxdepth 1 | wc -l)" "один venv"
    assert_eq "$(readlink "$BASE/releases/$C0/.venv")" "$(readlink "$BASE/releases/$s2/.venv")" "тот же venv"
    assert_link_to "$BASE/current" "$s2"
    assert_eq "$C0"$'\n'"$s1"$'\n'"$s2" "$(cat "$BASE/state/deployed")"
    return 0
}

t_switch_stale_tmp_link_ignored() {
    local s1
    _ts_c0
    s1=$(commit "s1" docs/1.txt=1)
    # Остатки прерванного переключения: битые .tmp-ссылки.
    ln -s releases/0000000000000000000000000000000000000000 "$BASE/current.tmp" || fail ln
    ln -s "$T/нет-такого" "$STATIC_LINK.tmp" || fail ln
    ssh_deploy "$s1 auto"
    _ts_expect 0 deployed
    assert_link_to "$BASE/current" "$s1"
    assert_link_to "$STATIC_LINK" "$s1"
    assert_no_file "$BASE/current.tmp"
    assert_no_file "$STATIC_LINK.tmp"
    return 0
}

# --------------------------------------------------------------------------------------
# Провал после переключения: автооткат
# --------------------------------------------------------------------------------------

t_switch_stale_revision_rolls_back() {
    local s1
    _ts_c0
    s1=$(commit "s1: сломанный релиз" docs/1.txt=1)
    # /healthz/ нового релиза отдаёт прежнюю revision (старый процесс не перезапустился).
    STUB_HEALTH_STALE=$s1 ssh_deploy "$s1 auto"
    _ts_expect 3 rolled-back
    assert_eq $'step=fetch ok\nstep=preflight ok\nstep=direction ok\nstep=hold ok\nstep=build ok\nstep=check-migrations ok\nstep=plan ok\nstep=backup skip\nstep=migrate skip\nstep=switch ok\nstep=restart ok\nstep=schedules ok\nstep=health fail\nstep=rollback ok\nresult=3 rolled-back' \
        "$(cat "$T/out")" "строки статуса"
    assert_link_to "$BASE/current" "$C0"
    assert_link_to "$STATIC_LINK" "$C0"
    assert_eq "releases/$C0" "$(readlink "$BASE/current")" "current"
    assert_eq "$C0" "$(cat "$BASE/state/deployed")" "s1 не в state/deployed"
    # Проверка жизни previous прошла (revision = previous); перезапуск — дважды (выкат и откат).
    assert_grep "$(_ts_log)" "проверка жизни ${C0:0:7}: пройдена"
    assert_grep "$(_ts_log)" "проверка жизни ${s1:0:7}: не пройдена"
    assert_eq 2 "$(_ts_restarts)" "перезапусков cargointer"
    assert_eq 0 "$(calls_count 'qcluster-check')" "после отката отложенной проверки нет"
    assert_eq 1 "$(_ts_tg_new)" "одно сообщение"
    assert_grep "$(_ts_tg_last)" '^⚠️ откатился'
    assert_grep "$(_ts_tg_last)" 'шаг health'
    assert_grep "$(_ts_tg_last)" 'журнал \(последние 20 строк\)'
    assert_grep "$(_ts_tg_last)" '^• s1: сломанный релиз$'
    _ts_clean_exit
    return 0
}

t_switch_rollback_uses_no_block_for_qcluster() {
    local s1
    _ts_c0
    s1=$(commit "s1" docs/1.txt=1)
    STUB_HEALTH_STALE=$s1 ssh_deploy "$s1 auto"
    _ts_expect 3 rolled-back
    assert_no_grep "$STUB_DIR/calls.log" 'DENIED'
    assert_eq 2 "$(calls_count '^sudo -n /usr/bin/systemctl restart --no-block cargointer-qcluster$')" "--no-block"
    assert_eq 0 "$(calls_count '^sudo -n /usr/bin/systemctl restart cargointer-qcluster$')" "блокирующий restart"
    assert_eq "$_TS_SUDO3"$'\n'"$_TS_SUDO3" "$(grep '^sudo ' "$STUB_DIR/calls.log")" "выкат и откат — те же три команды"
    return 0
}

t_switch_rollback_fails_exit4_no_retries() {
    local s1
    _ts_c0
    s1=$(commit "s1" docs/1.txt=1)
    STUB_HEALTH_DOWN=1 ssh_deploy "$s1 auto"
    _ts_expect 4 critical
    assert_eq 'step=health fail' "$(grep '^step=health' "$T/out")" "шаг health"
    assert_eq 'step=rollback fail' "$(grep '^step=rollback' "$T/out")" "шаг rollback"
    # Ровно два переключения ссылок (на новый и обратно) и два перезапуска — без повторов.
    # Строки журнала исполнителя (не копии в тексте Telegram, которые журналирует обёртка).
    assert_eq 2 "$(grep -Ec '^[0-9-]+ [0-9:]+ deploy\[[0-9a-f-]+\]: переключение ссылок на ' "$(_ts_log)")" \
        "переключений ссылок"
    assert_eq 2 "$(_ts_restarts)" "перезапусков cargointer"
    assert_link_to "$BASE/current" "$C0"
    assert_link_to "$STATIC_LINK" "$C0"
    assert_eq "$C0" "$(cat "$BASE/state/deployed")"
    assert_eq 1 "$(_ts_tg_new)"
    assert_grep "$(_ts_tg_last)" '^🛑 КРИТИЧНО: откат не помог'
    _ts_clean_exit
    return 0
}

t_switch_static_600_fails_health() {
    local s1
    _ts_c0
    s1=$(commit "s1" docs/1.txt=1)
    # Первый restart делает base.css нового релиза нечитаемым для Nginx (600 → 403).
    STUB_SUDO_CHMOD_STATIC=600 ssh_deploy "$s1 auto"
    _ts_expect 3 rolled-back
    assert_eq 600 "$(stat -c %a "$BASE/releases/$s1/static/admin/css/base.css")" "стенд: chmod сработал"
    assert_grep "$(_ts_log)" 'admin/css/base\.css.*403'
    assert_link_to "$BASE/current" "$C0"
    assert_link_to "$STATIC_LINK" "$C0"
    assert_grep "$(_ts_log)" "проверка жизни ${C0:0:7}: пройдена"
    return 0
}

t_switch_term_during_restart_interrupted() {
    local s1
    _ts_c0
    s1=$(commit "s1" docs/1.txt=1)
    STUB_SIGNAL_ON='sudo:restart cargointer$' STUB_SIGNAL=TERM STUB_SIGNAL_SLEEP=1 ssh_deploy "$s1 auto"
    # TERM после переключения: шаг restart доделан (все три команды), дальше — 4 interrupted,
    # без отката; inprogress сохранён (его разбирает abort).
    _ts_expect 4 interrupted
    assert_eq 3 "$(calls_count '^sudo ')" "шаг restart доделан"
    assert_eq 0 "$(calls_count 'setup_background_schedules')" "дальше не пошли"
    assert_eq 0 "$(calls_count '^curl .*healthz')" "проверки жизни нет"
    assert_link_to "$BASE/current" "$s1"
    assert_eq restart "$(state_value inprogress step)" "inprogress.step"
    assert_eq "$C0" "$(state_value inprogress previous)"
    assert_eq "$C0" "$(cat "$BASE/state/deployed")"
    return 0
}

# --------------------------------------------------------------------------------------
# Хранение
# --------------------------------------------------------------------------------------

t_switch_release_rotation() {
    local r=() i name v rels venvs want
    _ts_c0
    for i in 1 2 3 4 5; do
        r[i]=$(commit "r$i: зависимости $i" "constraints.txt=Django==5.2.1$i")
        ssh_deploy "${r[i]} auto"
        _ts_expect 0 deployed "выкат r$i"
    done
    # current r5, предыдущий r4 и KEEP_RELEASES (3) последних: r5, r4, r3.
    rels=$(find "$BASE/releases" -mindepth 1 -maxdepth 1 -printf '%f\n' | sort)
    want=$(printf '%s\n' "${r[3]}" "${r[4]}" "${r[5]}" | sort)
    assert_eq "$want" "$rels" "релизы после 5 выкатов"
    git -C "$BASE/repo.git" worktree list --porcelain >"$T/wt.list" 2>&1 || fail "git worktree list"
    assert_no_grep "$T/wt.list" '^prunable'
    assert_eq 4 "$(grep -c '^worktree ' "$T/wt.list")" "bare + 3 релиза"
    # venv: только те, на которые ссылаются оставшиеся релизы (они же 3 последних).
    venvs=$(find "$BASE/venvs" -mindepth 1 -maxdepth 1 -printf '%f\n' | sort)
    want=$(for name in "${r[3]}" "${r[4]}" "${r[5]}"; do
        v=$(readlink "$BASE/releases/$name/.venv")
        printf '%s\n' "${v##*/}"
    done | sort)
    assert_eq "$want" "$venvs" "venv после 5 выкатов"
    assert_link_to "$BASE/current" "${r[5]}"
    return 0
}

# --------------------------------------------------------------------------------------
# Режим rollback
# --------------------------------------------------------------------------------------

t_switch_rollback_mode_success() {
    local s1
    _ts_c0
    s1=$(commit "s1: сломанная выдача" docs/1.txt=1)
    ssh_deploy "$s1 auto"
    _ts_expect 0 deployed "выкат s1"
    : >"$STUB_DIR/calls.log"
    ssh_deploy "$C0 rollback"
    _ts_expect 0 rolled-back-to-target
    assert_eq $'step=fetch ok\nstep=preflight ok\nstep=direction ok\nstep=build ok\nstep=switch ok\nstep=restart ok\nstep=schedules ok\nstep=health ok\nstep=cleanup ok\nresult=0 rolled-back-to-target' \
        "$(cat "$T/out")" "строки статуса"
    assert_eq 0 "$(calls_count '^(pg_dump|psql) ')" "pg_dump"
    assert_eq 0 "$(calls_count 'manage\.py migrate')" "migrate"
    assert_eq 0 "$(calls_count 'check_migrations\.py')" "check_migrations.py"
    assert_link_to "$BASE/current" "$C0"
    assert_link_to "$STATIC_LINK" "$C0"
    assert_eq "$_TS_SUDO3" "$(grep '^sudo ' "$STUB_DIR/calls.log")" "перезапуск"
    assert_eq "$C0"$'\n'"$s1" "$(cat "$BASE/state/deployed")" "deployed без дубля"
    assert_eq 1 "$(calls_count '--qcluster-check')" "отложенная проверка qcluster"
    # Сообщение: «откатываются:» и коммиты SHA..previous (git log previous..sha пуст).
    assert_grep "$(_ts_tg_last)" '^✅ '
    assert_grep "$(_ts_tg_last)" '^откатываются:$'
    assert_grep "$(_ts_tg_last)" '^• s1: сломанная выдача$'
    assert_no_grep "$(_ts_tg_last)" 'расписания на отсутствующие функции'
    _ts_clean_exit
    return 0
}

t_switch_rollback_to_deployed_removed_release() {
    local i s=()
    _ts_c0
    for i in 1 2 3; do
        s[i]=$(commit "s$i" "docs/$i.txt=$i")
        ssh_deploy "${s[i]} auto"
        _ts_expect 0 deployed "выкат s$i"
    done
    assert_no_file "$BASE/releases/$C0"
    ssh_deploy "$C0 rollback"
    _ts_expect 0 rolled-back-to-target
    assert_eq "$C0" "$(cat "$BASE/releases/$C0/REVISION")" "релиз пересобран"
    assert_eq "$C0" "$(git -C "$BASE/releases/$C0" rev-parse HEAD)"
    assert_file "$BASE/releases/$C0/static/admin/css/base.css"
    assert_link_to "$BASE/current" "$C0"
    assert_link_to "$STATIC_LINK" "$C0"
    assert_grep "$(_ts_log)" "проверка жизни ${C0:0:7}: пройдена"
    return 0
}

t_switch_rollback_checks_schedules_in_target() {
    local s1 rel n
    _ts_c0
    s1=$(commit "s1: новые расписания" docs/1.txt=1)
    ssh_deploy "$s1 auto"
    _ts_expect 0 deployed "выкат s1"
    : >"$STUB_DIR/calls.log"
    printf 'UNIMPORTABLE myprofile.tasks.new_report\nпрочий вывод\nUNIMPORTABLE x.gone\n' >"$STUB_DIR/shell.default"
    rel=$BASE/releases/$C0
    ssh_deploy "$C0 rollback"
    _ts_expect 0 rolled-back-to-target
    assert_eq 1 "$(calls_count "^venv-python DSM=cargo\\.settings cwd=$rel $rel/manage\\.py shell -c ")" \
        "shell -c в целевом релизе"
    _ts_before '^curl .*/healthz/' 'manage\.py shell -c ' "проверка расписаний после проверки жизни"
    n=$(cat "$STUB_DIR/.count.shell")
    assert_grep "$STUB_DIR/shell.$n.code" 'django_q\.models'
    assert_grep "$STUB_DIR/shell.$n.code" 'Schedule'
    assert_grep "$STUB_DIR/shell.$n.code" 'importlib'
    assert_grep "$(_ts_tg_last)" 'расписания на отсутствующие функции: myprofile\.tasks\.new_report, x\.gone; не удалены'
    assert_no_grep "$(_ts_tg_last)" 'прочий вывод'
    return 0
}

# --------------------------------------------------------------------------------------
# Хост проверки жизни
# --------------------------------------------------------------------------------------

t_switch_health_host_default_when_unset() {
    local s1
    _ts_c0
    _ts_env_set CANONICAL_SITE_URL
    _ts_env_set DEPLOY_HEALTH_HOST
    s1=$(commit "s1" docs/1.txt=1)
    ssh_deploy "$s1 auto"
    _ts_expect 0 deployed
    assert_grep "$STUB_DIR/calls.log" '^curl .*--resolve cargointer\.kz:443:127\.0\.0\.1 .*https://cargointer\.kz/healthz/$'
    assert_grep "$(_ts_log)" 'хост cargointer\.kz'
    return 0
}

# _ts_health_direct SHA — health_check исполнителя (common.sh + switch.sh) напрямую; код — возвращается.
_ts_health_direct() {
    # shellcheck disable=SC2016  # $1/$2 раскрывает вызываемый bash
    bash -c 'set -Eeuo pipefail; . "$1/common.sh"; . "$1/switch.sh"; load_config
        RUNID=20261215000000-abcdef; health_check "$2"' _ "$REPO_ROOT/deploy/lib" "$1" \
        </dev/null >"$T/health.out" 2>&1
}

# _ts_health_case ОПИСАНИЕ HOST ADDR — проверка жизни C0 прошла через --resolve HOST:443:ADDR.
_ts_health_case() {
    : >"$STUB_DIR/calls.log"
    _ts_health_direct "$C0" || fail "$1: health_check провалился: $(_short "$T/health.out"); журнал: $(tail -n 5 "$(_ts_log)" | tr '\n' '|')"
    assert_grep "$STUB_DIR/calls.log" "^curl .*--resolve ${2//./\\.}:443:${3//./\\.} .*https://${2//./\\.}/healthz/\$"
    # Все запросы (healthz и статика) — к этому хосту и адресу.
    assert_eq '' "$(grep '^curl ' "$STUB_DIR/calls.log" | grep -Fv -- "--resolve $2:443:$3 ")" "$1: другие --resolve"
    assert_eq '' "$(grep '^curl ' "$STUB_DIR/calls.log" | grep -Fv -- " https://$2/")" "$1: другие URL"
}

t_switch_health_host_variants() {
    _ts_c0
    _ts_env_set CANONICAL_SITE_URL 'https://cargointer.kz/'
    _ts_health_case 'завершающий /' cargointer.kz 127.0.0.1
    _ts_env_set CANONICAL_SITE_URL 'https://cargointer.kz:443/x'
    _ts_health_case 'порт и путь' cargointer.kz 127.0.0.1
    _ts_env_set DEPLOY_HEALTH_HOST h.kz
    _ts_health_case 'DEPLOY_HEALTH_HOST главнее' h.kz 127.0.0.1
    _ts_env_set DEPLOY_HEALTH_ADDR 10.0.0.5
    _ts_health_case 'DEPLOY_HEALTH_ADDR' h.kz 10.0.0.5
    assert_grep "$(_ts_log)" 'хост h\.kz'
    # Провал: revision не та — 1 (после HEALTH_TIMEOUT).
    _ts_env_set DEPLOY_HEALTH_ADDR
    _ts_health_direct 0123456789abcdef0123456789abcdef01234567
    assert_code 1 "чужая revision"
    return 0
}

# --------------------------------------------------------------------------------------
# Сообщение
# --------------------------------------------------------------------------------------

t_notify_cyrillic_subjects() {
    local s1
    _ts_c0
    s1=$(commit "Исправить выдачу" docs/1.txt=1)
    ssh_deploy "$s1 auto"
    _ts_expect 0 deployed
    grep -Fqx '• Исправить выдачу' "$(_ts_tg_last)" ||
        fail "в Telegram нет строки «• Исправить выдачу»: $(_short "$(_ts_tg_last)")"
    return 0
}

t_switch_wrapper_outdated_hint() {
    local s1
    _ts_c0
    cp "$WRAPPER" "$T/wrapper-old" || fail cp
    printf '# старая версия\n' >>"$T/wrapper-old"
    conf_set WRAPPER "$T/wrapper-old"
    s1=$(commit "s1" docs/1.txt=1)
    ssh_deploy "$s1 auto"
    _ts_expect 0 deployed
    assert_grep "$(_ts_tg_last)" 'обёртка на сервере устарела — переустановите \(SETUP\.txt, раздел «Обёртка»\)'
    # Таймер qcluster зовёт обёртку из конфига.
    assert_grep "$STUB_DIR/calls.log" "^systemd-run .*--on-active=55m .*/bin/bash $T/wrapper-old --qcluster-check "
    return 0
}
