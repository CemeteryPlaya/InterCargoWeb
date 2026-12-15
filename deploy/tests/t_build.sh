#!/usr/bin/env bash
# Тесты сборки релиза (Задача 10): build_release (спека «Исполнитель», шаг 6), fail_before_switch,
# cleanup_old_releases («Хранение»), режим bootstrap (`cargointer-deploy --bootstrap <sha>`).
# Шаг миграций (Задача 11) и переключение (Задача 12) настоящие: `auto`, прошедший сборку,
# заканчивается 0 deployed.
# Раннер: bash deploy/tests/test_deploy.sh build_

# --------------------------------------------------------------------------------------
# Помощники (префикс _tb_)
# --------------------------------------------------------------------------------------

_tb_log() {
    printf '%s\n' "$BASE/shared/logs/deploy.log"
}

# _tb_expect CODE WORD [ОПИСАНИЕ] — код и итоговая строка последнего запуска обёртки.
_tb_expect() {
    local rc
    rc=$(cat "$T/code")
    [[ $rc == "$1" ]] ||
        fail "код выхода $rc, ожидался $1${3:+ ($3)}; out: $(_short "$T/out"); журнал: $(tail -n 8 "$(_tb_log)" | tr '\n' '|')"
    assert_eq "result=$1 $2" "$(tail -n 1 "$T/out")" "итог${3:+ ($3)}"
    assert_only_status_lines "$T/out"
    assert_eq '' "$(cat "$T/err")" "stderr${3:+ ($3)}"
}

# _tb_mode PATH — права (восьмерично).
_tb_mode() {
    stat -c %a "$1"
}

# _tb_hash REL — ожидаемое имя venv: sha256(requirements.txt + constraints.txt), первые 16 hex.
_tb_hash() {
    cat "$1/requirements.txt" "$1/constraints.txt" | sha256sum | cut -c1-16
}

# _tb_tg_all — все сообщения Telegram теста одним файлом; печатает путь.
_tb_tg_all() {
    local f
    : >"$T/tg-all"
    for f in "$STUB_DIR"/tg/*.txt; do
        if [[ -f $f ]]; then cat "$f" >>"$T/tg-all"; fi
    done
    printf '%s\n' "$T/tg-all"
}

# _tb_untouched — до переключения прод не трогается: ни sudo, ни pg_dump, ни применения миграций
# (`migrate --plan` шага plan только читает БД — допустим).
_tb_untouched() {
    assert_eq 0 "$(calls_count '^(sudo|pg_dump) ')" "sudo/pg_dump"
    assert_eq 0 "$(calls_count 'manage\.py migrate( --noinput)?$')" "migrate"
}

# _tb_no_db — выкат без миграций в БД: ни pg_dump, ни применения миграций.
_tb_no_db() {
    assert_eq 0 "$(calls_count '^pg_dump ')" "pg_dump"
    assert_eq 0 "$(calls_count 'manage\.py migrate( --noinput)?$')" "migrate"
}

readonly _TB_OK_AUTO=$'step=fetch ok\nstep=preflight ok\nstep=direction ok\nstep=hold ok\nstep=build ok\nstep=check-migrations ok\nstep=plan ok\nstep=backup skip\nstep=migrate skip\nstep=switch ok\nstep=restart ok\nstep=schedules ok\nstep=health ok\nstep=cleanup ok\nresult=0 deployed'

# _tb_clean_exit — после итога: inprogress удалён, run/ пуст, блокировка свободна.
_tb_clean_exit() {
    local left
    assert_no_file "$BASE/state/inprogress"
    left=$(find "$BASE/state/run" -mindepth 1 -maxdepth 1 2>/dev/null | head -n 1)
    assert_eq '' "$left" "state/run/<runid> удалён"
    flock -n "$BASE/state/lock" true || fail "блокировка state/lock не освобождена"
}

# _tb_no_worktree SHA — релиза SHA нет ни на диске, ни в списке worktree repo.git.
_tb_no_worktree() {
    assert_no_file "$BASE/releases/$1"
    git -C "$BASE/repo.git" worktree list --porcelain >"$T/wt.list" 2>&1 || fail "git worktree list"
    assert_no_grep "$T/wt.list" "releases/$1"
    assert_no_grep "$T/wt.list" '^prunable'
}

# _tb_built SHA — релиз SHA собран полностью (worktree, REVISION, ссылки, venv, статика, права).
_tb_built() {
    local rel="$BASE/releases/$1" hash n d
    assert_file "$rel/manage.py"
    assert_eq "$1" "$(cat "$rel/REVISION")" "REVISION"
    assert_eq "$1" "$(git -C "$rel" rev-parse HEAD)" "HEAD релиза"
    hash=$(_tb_hash "$rel")
    [[ -L $rel/.venv ]] || fail "$rel/.venv — не ссылка"
    assert_eq "../../venvs/$hash" "$(readlink "$rel/.venv")" ".venv"
    assert_file "$BASE/venvs/$hash/.complete"
    [[ -x $rel/.venv/bin/python ]] || fail "нет $rel/.venv/bin/python"
    for n in .env logs bot.log; do
        assert_eq "../../shared/$n" "$(readlink "$rel/$n")" "ссылка $n"
    done
    assert_file "$rel/static/admin/css/base.css"
    assert_eq 644 "$(_tb_mode "$rel/static/admin/css/base.css")" "права base.css"
    for d in "$rel/static" "$rel/static/admin" "$rel/static/admin/css" "$rel" "$BASE/releases" "$BASE"; do
        assert_eq 755 "$(_tb_mode "$d")" "права $d"
    done
    git -C "$BASE/repo.git" worktree list --porcelain >"$T/wt.list" 2>&1 || fail "git worktree list"
    assert_grep "$T/wt.list" "^worktree $rel\$"
}

# _tb_c0_s1 [путь=содержимое...] — C0 и S1 (с указанными файлами, по умолчанию docs/1.txt) в
# main; current = C0 через fake_current (без venv).
_tb_c0_s1() {
    C0=$(commit_c0)
    if (($#)); then
        S1=$(commit "s1" "$@")
    else
        S1=$(commit "s1: обычный" docs/1.txt=1)
    fi
    fake_current "$C0"
}

# _tb_cleanup OUT — cleanup_old_releases исполнителя (common.sh + build.sh) в отдельном bash;
# вывод — в OUT (журнал исполнителя — в deploy.log).
_tb_cleanup() {
    # shellcheck disable=SC2016  # $1/$2 раскрывает вызываемый bash
    bash -c 'set -Eeuo pipefail; . "$1"; . "$2"; load_config; cleanup_old_releases' _ \
        "$REPO_ROOT/deploy/lib/common.sh" "$REPO_ROOT/deploy/lib/build.sh" >"$1" 2>&1
}

readonly _TB_NEW_DEPS='constraints.txt=Django==5.2.8
asgiref==3.8.1
sqlparse==0.5.3'

# --------------------------------------------------------------------------------------
# bootstrap
# --------------------------------------------------------------------------------------

t_build_bootstrap_builds_without_switch() {
    local c0 rel
    c0=$(commit_c0)
    rel=$BASE/releases/$c0
    local_deploy --bootstrap "$c0"
    _tb_expect 0 deployed
    assert_eq $'step=fetch ok\nstep=preflight ok\nstep=build ok\nresult=0 deployed' "$(cat "$T/out")" "строки статуса"
    _tb_built "$c0"
    assert_no_file "$BASE/current"
    assert_no_file "$STATIC_LINK"
    _tb_untouched
    assert_eq 0 "$(calls_count '^systemd-run ')" "bootstrap — на переднем плане, без systemd-run"
    assert_eq 1 "$(calls_count '^python3 -m venv ')" "venv создан"
    assert_eq 1 "$(calls_count "^venv-python DSM=cargo\\.settings cwd=$rel -m pip install -r requirements\\.txt -c constraints\\.txt\$")" "pip"
    assert_eq 1 "$(calls_count "^venv-python DSM=cargo\\.settings cwd=$rel $rel/manage\\.py check --deploy --fail-level ERROR\$")" "check --deploy"
    assert_eq 1 "$(calls_count "^venv-python DSM=cargo\\.settings cwd=$rel $rel/manage\\.py collectstatic --noinput\$")" "collectstatic"
    assert_eq "$c0" "$(cat "$BASE/state/deployed")" "state/deployed"
    assert_grep "$(_tb_tg_all)" '✅'
    _tb_clean_exit
    return 0
}

t_build_bootstrap_records_deployed() {
    local c0 s1
    c0=$(commit_c0)
    s1=$(commit "s1" docs/1.txt=1)
    local_deploy --bootstrap "$c0"
    _tb_expect 0 deployed "первый"
    assert_eq "$c0" "$(cat "$BASE/state/deployed")"
    # Повтор того же SHA: релиз переиспользуется, строка в deployed не дублируется.
    local_deploy --bootstrap "$c0"
    _tb_expect 0 deployed "повтор"
    assert_eq "$c0" "$(cat "$BASE/state/deployed")" "без дубля"
    assert_eq 1 "$(calls_count '^python3 -m venv ')" "venv собран один раз"
    local_deploy --bootstrap "$s1"
    _tb_expect 0 deployed "второй SHA"
    assert_eq "$c0"$'\n'"$s1" "$(cat "$BASE/state/deployed")" "дописывается в конец"
    _tb_built "$s1"
    # install_current (фикстура перехода) работает через --bootstrap.
    install_current "$c0"
    assert_link_to "$BASE/current" "$c0"
    assert_link_to "$STATIC_LINK" "$c0"
    _tb_clean_exit
    return 0
}

# _tb_current_intact SHA MARKER — current (релиз SHA) цел: ссылка, worktree в списке git,
# .venv, файлы и неотслеживаемый MARKER на месте.
_tb_current_intact() {
    local rel="$BASE/releases/$1"
    assert_link_to "$BASE/current" "$1"
    assert_file "$rel/manage.py"
    assert_file "$rel/$2"
    [[ -L $rel/.venv && -e $rel/.venv/bin/python ]] || fail "у current нет .venv"
    assert_eq "$1" "$(cat "$rel/REVISION")" "REVISION current"
    git -C "$BASE/repo.git" worktree list --porcelain >"$T/wt.list" 2>&1 || fail "git worktree list"
    assert_grep "$T/wt.list" "^worktree $rel\$"
}

t_build_bootstrap_refused_when_current_exists() {
    local c0 s1 runid=20261215120000-abcdef
    c0=$(commit_c0)
    s1=$(commit "s1" docs/1.txt=1)
    install_current "$c0"
    printf 'заметки\n' >"$BASE/current/notes.txt"
    cp "$BASE/state/deployed" "$T/deployed.before" || fail cp
    # Обёртка: bootstrap только для перехода.
    local_deploy --bootstrap "$s1"
    _tb_expect 2 refused "есть current"
    assert_no_file "$BASE/releases/$s1"
    cmp -s "$T/deployed.before" "$BASE/state/deployed" || fail "state/deployed изменён"
    assert_grep "$(_tb_tg_all)" 'bootstrap только для перехода: current уже есть — используйте auto/rollback'
    # SHA самого current (дерево не чисто) — тоже отказ, current цел.
    local_deploy --bootstrap "$c0"
    _tb_expect 2 refused "bootstrap current"
    _tb_current_intact "$c0" notes.txt
    cmp -s "$T/deployed.before" "$BASE/state/deployed" || fail "state/deployed изменён"
    # Исполнитель (страховка в mode_bootstrap): тот же отказ, ничего не собрано.
    bash "$REPO_ROOT/deploy/deploy.sh" "$runid" "$s1" bootstrap </dev/null >"$T/out" 2>"$T/err"
    assert_code 2 "исполнитель bootstrap при current"
    assert_eq $'step=fetch ok\nstep=preflight fail\nresult=2 refused' "$(cat "$BASE/state/status.$runid")" "статус исполнителя"
    assert_no_file "$BASE/releases/$s1"
    cmp -s "$T/deployed.before" "$BASE/state/deployed" || fail "state/deployed изменён исполнителем"
    assert_grep "$(_tb_log)" 'bootstrap только для перехода'
    _tb_current_intact "$c0" notes.txt
    assert_eq 0 "$(calls_count '^(python3|venv-python) ')" "сборки не было"
    _tb_clean_exit
    return 0
}

# remove_release и build_release (напрямую) никогда не удаляют релиз current.
t_build_current_release_never_removed() {
    local c0 runid=20261215120001-abcdef rc=0
    c0=$(commit_c0)
    install_current "$c0"
    printf 'заметки\n' >"$BASE/current/notes.txt"
    # shellcheck disable=SC2016  # $1…$3 раскрывает вызываемый bash
    bash -c 'set -Eeuo pipefail; . "$1"; . "$2"; load_config; remove_release "$3"' _ \
        "$REPO_ROOT/deploy/lib/common.sh" "$REPO_ROOT/deploy/lib/build.sh" "$c0" >"$T/rr.out" 2>&1 || rc=$?
    [[ $rc != 0 ]] || fail "remove_release current вернул 0"
    _tb_current_intact "$c0" notes.txt
    assert_grep "$(_tb_log)" 'current, не удаляется'
    # build_release SHA current с грязным деревом: провал без пересоздания.
    rc=0
    # shellcheck disable=SC2016  # $1…$4 раскрывает вызываемый bash
    bash -c 'set -Eeuo pipefail; . "$1"; . "$2"; load_config; RUNID=$3 SHA=$4 MODE=bootstrap
        CUR_STEP=fetch; PREVIOUS=$(sha_of_current); build_release "$SHA"' _ \
        "$REPO_ROOT/deploy/lib/common.sh" "$REPO_ROOT/deploy/lib/build.sh" "$runid" "$c0" \
        >"$T/br.out" 2>&1 || rc=$?
    assert_eq 3 "$rc" "build_release current с грязным деревом"
    assert_eq 'result=3 not-deployed' "$(tail -n 1 "$BASE/state/status.$runid")" "итог"
    _tb_current_intact "$c0" notes.txt
    assert_eq 0 "$(calls_count '^(python3|venv-python) ')" "сборки не было"
    return 0
}

t_build_bootstrap_validates_args_and_sha() {
    local c0 side
    c0=$(commit_c0)
    side=$(commit_side feature "side" docs/side.txt=1)
    local_deploy --bootstrap
    _tb_expect 2 bad-args "без SHA"
    local_deploy --bootstrap "${c0:0:7}"
    _tb_expect 2 bad-args "короткий SHA"
    local_deploy --bootstrap "$c0" extra
    _tb_expect 2 bad-args "лишний аргумент"
    local_deploy --bootstrap "$side"
    _tb_expect 2 refused "не в origin/main"
    local_deploy --bootstrap "$(commit_unsupported)"
    _tb_expect 2 refused "неподдерживаемый"
    # Блокировка занята — сразу busy, без ожидания.
    exec 8>>"$BASE/state/lock"
    flock -n 8 || fail "не взята блокировка теста"
    local_deploy --bootstrap "$c0"
    _tb_expect 2 busy "блокировка"
    exec 8>&-
    # Мёртвый inprogress — прерванный выкат разбирает только abort.
    printf 'pid=1\nsha=%s\nstep=build\n' "$c0" >"$BASE/state/inprogress"
    local_deploy --bootstrap "$c0"
    _tb_expect 4 interrupted "есть inprogress"
    rm -f "$BASE/state/inprogress"
    assert_no_file "$BASE/releases/$c0"
    assert_no_file "$BASE/state/deployed"
    assert_eq 0 "$(calls_count '^(df|python3|venv-python) ')" "до сборки не дошло"
    return 0
}

# --------------------------------------------------------------------------------------
# venv по хэшу зависимостей
# --------------------------------------------------------------------------------------

t_build_venv_reused_when_deps_same() {
    local c0 s1 h0
    c0=$(commit_c0)
    s1=$(commit "s1" docs/1.txt=1)
    install_current "$c0"
    h0=$(_tb_hash "$BASE/releases/$c0")
    ssh_deploy "$s1 auto"
    # После сборки — шаг миграций (план пуст: backup и migrate — skip), затем переключение.
    _tb_expect 0 deployed
    assert_eq "$_TB_OK_AUTO" "$(cat "$T/out")" "строки статуса"
    _tb_built "$s1"
    assert_eq "../../venvs/$h0" "$(readlink "$BASE/releases/$s1/.venv")" "тот же venv"
    assert_eq 0 "$(calls_count '^python3 -m venv ')" "venv не создавался"
    assert_eq 0 "$(calls_count ' -m pip install ')" "pip не вызывался"
    assert_eq 1 "$(find "$BASE/venvs" -mindepth 1 -maxdepth 1 | wc -l)" "один venv"
    assert_link_to "$BASE/current" "$s1"
    _tb_no_db
    return 0
}

t_build_venv_new_when_deps_changed() {
    local c0 s1 h0 h1
    c0=$(commit_c0)
    s1=$(commit "s1: обновлён Django" "$_TB_NEW_DEPS")
    install_current "$c0"
    h0=$(_tb_hash "$BASE/releases/$c0")
    ssh_deploy "$s1 auto"
    _tb_expect 0 deployed
    _tb_built "$s1"
    h1=$(_tb_hash "$BASE/releases/$s1")
    [[ $h0 != "$h1" ]] || fail "хэш зависимостей не изменился"
    [[ $h1 =~ ^[0-9a-f]{16}$ ]] || fail "имя venv — 16 hex: $h1"
    assert_eq 1 "$(calls_count "^python3 -m venv $BASE/venvs/$h1\$")" "новый venv"
    assert_eq 1 "$(calls_count ' -m pip install -r requirements\.txt -c constraints\.txt$')" "pip"
    # venv прежнего релиза (теперь предыдущий) не тронут.
    assert_file "$BASE/venvs/$h0/.complete"
    assert_eq "../../venvs/$h0" "$(readlink "$BASE/releases/$c0/.venv")" "venv предыдущего не тронут"
    assert_link_to "$BASE/current" "$s1"
    return 0
}

t_build_incomplete_venv_rebuilt() {
    local c0 s1 h0
    c0=$(commit_c0)
    s1=$(commit "s1" docs/1.txt=1)
    install_current "$c0"
    h0=$(_tb_hash "$BASE/releases/$c0")
    rm -f "$BASE/venvs/$h0/.complete"
    printf 'остаток\n' >"$BASE/venvs/$h0/leftover"
    ssh_deploy "$s1 auto"
    _tb_expect 0 deployed
    _tb_built "$s1"
    assert_eq 1 "$(calls_count "^python3 -m venv $BASE/venvs/$h0\$")" "venv создан заново"
    assert_eq 1 "$(calls_count ' -m pip install ')" "pip заново"
    assert_no_file "$BASE/venvs/$h0/leftover"
    assert_file "$BASE/venvs/$h0/.complete"
    return 0
}

# --------------------------------------------------------------------------------------
# DJANGO_SETTINGS_MODULE
# --------------------------------------------------------------------------------------

t_build_every_manage_call_has_settings_module() {
    local c0 s1 n bad
    c0=$(commit_c0)
    s1=$(commit "s1: обновлён Django" "$_TB_NEW_DEPS")
    # Чужой DJANGO_SETTINGS_MODULE в окружении владельца не должен дойти до manage.py.
    export DJANGO_SETTINGS_MODULE=cargo.settings_dev
    install_current "$c0"
    unset DJANGO_SETTINGS_MODULE
    ssh_deploy "$s1 auto"
    _tb_expect 0 deployed
    cat "$STUB_DIR/calls.setup.log" "$STUB_DIR/calls.log" >"$T/all-calls"
    n=$(grep -c '^venv-python ' "$T/all-calls")
    ((n >= 6)) || fail "вызовов venv-python меньше ожидаемого: $n"
    bad=$(grep '^venv-python ' "$T/all-calls" | grep -v '^venv-python DSM=cargo\.settings ' || true)
    assert_eq '' "$bad" "venv-python без DJANGO_SETTINGS_MODULE=cargo.settings"
    assert_eq 2 "$(grep -c 'manage\.py check --deploy' "$T/all-calls")" "check в обоих запусках"
    assert_eq 2 "$(grep -c 'manage\.py collectstatic' "$T/all-calls")" "collectstatic в обоих запусках"
    return 0
}

# --------------------------------------------------------------------------------------
# Провалы до переключения
# --------------------------------------------------------------------------------------

t_build_pip_fail_exit3_current_untouched() {
    _tb_c0_s1 "$_TB_NEW_DEPS"
    STUB_PIP_FAIL=1 ssh_deploy "$S1 auto"
    _tb_expect 3 not-deployed "pip упал"
    assert_eq $'step=fetch ok\nstep=preflight ok\nstep=direction ok\nstep=hold ok\nstep=build fail\nresult=3 not-deployed' \
        "$(cat "$T/out")" "строки статуса"
    assert_eq 1 "$(calls_count ' -m pip install ')" "pip вызван"
    assert_eq 0 "$(calls_count 'manage\.py ')" "после pip ничего"
    _tb_no_worktree "$S1"
    assert_link_to "$BASE/current" "$C0"
    assert_link_to "$STATIC_LINK" "$C0"
    assert_file "$BASE/releases/$C0/manage.py"
    assert_grep "$(_tb_tg_all)" 'шаг: build'
    _tb_untouched
    _tb_clean_exit
    return 0
}

t_build_check_fail_exit3_current_untouched() {
    _tb_c0_s1
    STUB_CHECK_FAIL=1 ssh_deploy "$S1 auto"
    _tb_expect 3 not-deployed "check --deploy упал"
    assert_eq 1 "$(calls_count 'manage\.py check --deploy --fail-level ERROR$')" "check вызван"
    assert_eq 0 "$(calls_count 'manage\.py collectstatic')" "collectstatic не вызван"
    _tb_no_worktree "$S1"
    assert_link_to "$BASE/current" "$C0"
    assert_link_to "$STATIC_LINK" "$C0"
    assert_grep "$(_tb_log)" 'check --deploy'
    _tb_untouched
    _tb_clean_exit
    return 0
}

t_build_low_disk_fails_before_build() {
    _tb_c0_s1
    STUB_DF_KB=100 ssh_deploy "$S1 auto"
    _tb_expect 3 not-deployed "мало места"
    assert_eq 1 "$(calls_count "^df -Pk $BASE\$")" "df вызван"
    assert_no_file "$BASE/releases/$S1"
    assert_eq 0 "$(calls_count '^(python3|venv-python) ')" "сборки не было"
    assert_grep "$(_tb_log)" 'мало места'
    assert_link_to "$BASE/current" "$C0"
    _tb_untouched
    _tb_clean_exit
    # Порог — MIN_FREE_KB_BUILD: при пороге ниже свободного места сборка идёт.
    conf_set MIN_FREE_KB_BUILD 50
    STUB_DF_KB=100 ssh_deploy "$S1 auto"
    _tb_expect 0 deployed "порог из конфига"
    assert_eq 'step=build ok' "$(grep '^step=build' "$T/out")" "сборка прошла"
    # bootstrap при существующем current — отказ (только для перехода), current цел.
    rm -f "$BASE/state/deployed"
    conf_set MIN_FREE_KB_BUILD 1572864
    STUB_DF_KB=100 local_deploy --bootstrap "$C0"
    _tb_expect 2 refused "bootstrap при current"
    assert_no_file "$BASE/state/deployed"
    assert_file "$BASE/releases/$C0/manage.py"
    assert_link_to "$BASE/current" "$S1"
    # bootstrap (перехода) при нехватке места ничего не создаёт и не пишет deployed.
    rm -f "$BASE/current"
    S2=$(commit "s2" docs/2.txt=2)
    STUB_DF_KB=100 local_deploy --bootstrap "$S2"
    _tb_expect 3 not-deployed "bootstrap: мало места"
    assert_no_file "$BASE/state/deployed"
    assert_no_file "$BASE/releases/$S2"
    return 0
}

t_build_broken_env_link_exit3() {
    _tb_c0_s1
    # (а) shared/.env — битая ссылка: провал до сборки, релиз не создаётся.
    mv "$BASE/shared/.env" "$T/env.saved" || fail mv
    ln -s "$T/нет-такого.env" "$BASE/shared/.env" || fail ln
    ssh_deploy "$S1 auto"
    _tb_expect 3 not-deployed "битая shared/.env"
    assert_no_file "$BASE/releases/$S1"
    assert_eq 0 "$(calls_count '^(python3|venv-python) ')" "сборки не было"
    assert_grep "$(_tb_log)" 'shared/\.env'
    assert_link_to "$BASE/current" "$C0"
    _tb_clean_exit
    rm -f "$BASE/shared/.env"
    mv "$T/env.saved" "$BASE/shared/.env" || fail mv
    # (б) SHARED_LINKS без .env: в релизе .env не читается → 3, собранный релиз удалён.
    conf_set SHARED_LINKS 'logs bot.log'
    ssh_deploy "$S1 auto"
    _tb_expect 3 not-deployed ".env релиза не читается"
    _tb_no_worktree "$S1"
    assert_eq 0 "$(calls_count '^(python3|venv-python) ')" "до venv не дошло"
    assert_grep "$(_tb_log)" 'releases/[0-9a-f]{40}/\.env'
    assert_link_to "$BASE/current" "$C0"
    _tb_untouched
    _tb_clean_exit
    return 0
}

# --------------------------------------------------------------------------------------
# Review Focus 4: остаток релиза после прерванной сборки
# --------------------------------------------------------------------------------------

t_build_reuses_leftover_worktree() {
    local rel h1
    # current — полноценный (install_current): второй запуск ниже откатывается на него.
    C0=$(commit_c0)
    S1=$(commit "s1" "$_TB_NEW_DEPS")
    install_current "$C0"
    rel=$BASE/releases/$S1
    # Исполнитель убит посреди pip: worktree есть, venv без .complete, статики нет.
    STUB_PY_KILL_ON='^pip install' ssh_deploy "$S1 auto"
    _tb_expect 4 executor-died "убит в pip"
    h1=$(_tb_hash "$rel")
    assert_file "$rel/manage.py"
    assert_file "$BASE/venvs/$h1"
    assert_no_file "$BASE/venvs/$h1/.complete"
    assert_no_file "$rel/static/admin/css/base.css"
    # Состояние прерванного выката разбирает abort (Задача 13); здесь — вручную.
    rm -f "$BASE/state/inprogress"
    mkdir -p "$rel/__pycache__" || fail mkdir
    printf 'метка\n' >"$rel/__pycache__/leftover-marker"
    # Сборка переиспользует остаток; проверка жизни нового релиза проваливается (устаревшая
    # revision) — откат на C0, собранный релиз S1 остаётся для следующего запуска.
    STUB_HEALTH_STALE=$S1 ssh_deploy "$S1 auto"
    _tb_expect 3 rolled-back "сборка прошла, проверка жизни — нет"
    assert_eq 'step=build ok' "$(grep '^step=build' "$T/out")" "сборка"
    assert_file "$rel/__pycache__/leftover-marker"
    assert_grep "$(_tb_log)" 'переиспользуется'
    _tb_built "$S1"
    assert_eq 2 "$(calls_count "^python3 -m venv $BASE/venvs/$h1\$")" "venv собран заново"
    assert_eq 2 "$(calls_count ' -m pip install ')" "pip заново"
    assert_eq 1 "$(calls_count 'manage\.py collectstatic')" "статика собрана"
    # Грязный остаток (изменён отслеживаемый файл): worktree пересоздаётся.
    assert_link_to "$BASE/current" "$C0"
    printf '# правка\n' >>"$rel/manage.py"
    ssh_deploy "$S1 auto"
    _tb_expect 0 deployed "грязный остаток"
    assert_no_file "$rel/__pycache__/leftover-marker"
    assert_eq '' "$(git -C "$rel" status --porcelain)" "worktree пересоздан чистым"
    _tb_built "$S1"
    assert_grep "$(_tb_log)" 'пересоздаётся'
    assert_link_to "$BASE/current" "$S1"
    _tb_no_db
    return 0
}

# --------------------------------------------------------------------------------------
# Хранение: cleanup_old_releases
# --------------------------------------------------------------------------------------

t_build_cleanup_old_releases() {
    local r=() i hA hB hC v
    r[0]=$(commit_c0)
    r[1]=$(commit "r1" docs/1.txt=1)
    r[2]=$(commit "r2: зависимости B" 'constraints.txt=Django==5.2.8')
    r[3]=$(commit "r3: зависимости C" 'constraints.txt=Django==5.2.9')
    r[4]=$(commit "r4: зависимости A" 'constraints.txt=Django==5.2.7
asgiref==3.8.1
sqlparse==0.5.3')
    r[5]=$(commit "r5" docs/5.txt=5)
    for i in 0 1 2 3 4 5; do
        local_deploy --bootstrap "${r[i]}"
        _tb_expect 0 deployed "bootstrap r$i"
    done
    hA=$(_tb_hash "$BASE/releases/${r[0]}")
    hB=$(_tb_hash "$BASE/releases/${r[2]}")
    hC=$(_tb_hash "$BASE/releases/${r[3]}")
    assert_eq "$hA" "$(_tb_hash "$BASE/releases/${r[4]}")" "r4 — снова venv A"
    [[ $hA != "$hB" && $hA != "$hC" && $hB != "$hC" ]] || fail "ожидались три разных venv"
    # Возраст релизов: r0 самый старый … r5 самый новый; venv: C старше B, A новее всех.
    for i in 0 1 2 3 4 5; do
        touch -d "$((60 - i * 10)) minutes ago" "$BASE/releases/${r[i]}" || fail touch
    done
    touch -d '50 minutes ago' "$BASE/venvs/$hC"
    touch -d '40 minutes ago' "$BASE/venvs/$hB"
    touch -d '1 minute ago' "$BASE/venvs/$hA"
    # current = r1 (старый), предыдущий по state/deployed = r0 (последний ≠ current).
    ln -sfn "releases/${r[1]}" "$BASE/current" || fail ln
    printf '%s\n' "${r[3]}" "${r[4]}" "${r[5]}" "${r[0]}" "${r[1]}" >"$BASE/state/deployed"
    conf_set KEEP_RELEASES 2
    _tb_cleanup "$T/cleanup.out" || fail "cleanup_old_releases: $(_short "$T/cleanup.out")"
    # Остаются: current r1, предыдущий r0, 2 последних r5, r4; удалены r2, r3.
    for i in 0 1 4 5; do
        assert_file "$BASE/releases/${r[i]}/manage.py"
    done
    _tb_no_worktree "${r[2]}"
    _tb_no_worktree "${r[3]}"
    git -C "$BASE/repo.git" worktree list --porcelain >"$T/wt.list" 2>&1 || fail "git worktree list"
    assert_eq 5 "$(grep -c '^worktree ' "$T/wt.list")" "bare + 4 релиза"
    # venv: A — на него ссылаются оставшиеся; B — без ссылок, но среди 2 последних; C — удалён.
    assert_file "$BASE/venvs/$hA/.complete"
    assert_file "$BASE/venvs/$hB/.complete"
    assert_no_file "$BASE/venvs/$hC"
    for v in "$BASE"/releases/*/.venv; do
        [[ -e $v ]] || fail "битая ссылка venv: $v"
    done
    # Повторный вызов ничего не ломает.
    _tb_cleanup "$T/cleanup2.out" || fail "повторный cleanup_old_releases: $(_short "$T/cleanup2.out")"
    for i in 0 1 4 5; do
        assert_file "$BASE/releases/${r[i]}/manage.py"
    done
    assert_file "$BASE/venvs/$hB/.complete"
    return 0
}
