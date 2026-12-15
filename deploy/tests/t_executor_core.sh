#!/usr/bin/env bash
# Тесты исполнителя deploy/deploy.sh (Задача 9): каркас, предпроверки, направление, задержка,
# сигналы; паритет env_get исполнителя (deploy/lib/common.sh) и обёртки.
# Исполнитель — настоящий: обёртка извлекает deploy/ коммита (commit_c0 копирует рабочий deploy/).
# current готовит fake_current (без venv) или install_current (через --bootstrap, Задача 10).
# Сборка (Задача 10), шаг миграций (Задача 11) и переключение (Задача 12) настоящие: выкат,
# прошедший проверки, заканчивается 0 deployed (rollback — 0 rolled-back-to-target).
# Раннер: bash deploy/tests/test_deploy.sh exec_

# --------------------------------------------------------------------------------------
# Помощники (префикс _te_)
# --------------------------------------------------------------------------------------

_te_log() {
    printf '%s\n' "$BASE/shared/logs/deploy.log"
}

# _te_expect CODE WORD [ОПИСАНИЕ] — код и итоговая строка последнего запуска обёртки.
_te_expect() {
    local rc
    rc=$(cat "$T/code")
    [[ $rc == "$1" ]] ||
        fail "код выхода $rc, ожидался $1${3:+ ($3)}; out: $(_short "$T/out"); журнал: $(tail -n 8 "$(_te_log)" | tr '\n' '|')"
    assert_eq "result=$1 $2" "$(tail -n 1 "$T/out")" "итог${3:+ ($3)}"
    assert_only_status_lines "$T/out"
    assert_eq '' "$(cat "$T/err")" "stderr${3:+ ($3)}"
}

# _te_deployed SHA... — дописать SHA в state/deployed.
_te_deployed() {
    local s
    for s in "$@"; do
        printf '%s\n' "$s" >>"$BASE/state/deployed"
    done
}

# _te_tg_all — все сообщения Telegram теста одним файлом ($T/tg-all); печатает путь.
_te_tg_all() {
    local f
    : >"$T/tg-all"
    for f in "$STUB_DIR"/tg/*.txt; do
        if [[ -f $f ]]; then cat "$f" >>"$T/tg-all"; fi
    done
    printf '%s\n' "$T/tg-all"
}

# _te_untouched — ни sudo, ни pg_dump, ни применения миграций (до переключения прод не трогается;
# `migrate --plan` шага plan только читает БД — допустим).
_te_untouched() {
    assert_eq 0 "$(calls_count '^(sudo|pg_dump) ')" "sudo/pg_dump"
    assert_eq 0 "$(calls_count 'manage\.py migrate( --noinput)?$')" "migrate"
}

# _te_no_db — выкат без миграций в БД: ни pg_dump, ни применения миграций (переключение и
# перезапуск — есть).
_te_no_db() {
    assert_eq 0 "$(calls_count '^pg_dump ')" "pg_dump"
    assert_eq 0 "$(calls_count 'manage\.py migrate( --noinput)?$')" "migrate"
}

# _te_clean_exit — после итога (не interrupted): inprogress удалён, run/ пуст, блокировка свободна.
_te_clean_exit() {
    assert_no_file "$BASE/state/inprogress"
    local left
    left=$(find "$BASE/state/run" -mindepth 1 -maxdepth 1 2>/dev/null | head -n 1)
    assert_eq '' "$left" "state/run/<runid> удалён"
    flock -n "$BASE/state/lock" true || fail "блокировка state/lock не освобождена"
}

# _te_two — C0 и S1 в main, current = C0 — полноценный (install_current: --bootstrap, venv,
# статика, ссылки current и STATIC_LINK; calls.log после фикстуры пуст).
_te_two() {
    C0=$(commit_c0)
    S1=$(commit "s1: обычный" docs/1.txt=1)
    install_current "$C0"
}

_te_po() {
    printf '%s\n' "$BASE/current/locale/ru/LC_MESSAGES/django.po"
}

# --------------------------------------------------------------------------------------
# Шаг 2: тот же SHA
# --------------------------------------------------------------------------------------

t_exec_same_sha_noop() {
    local c0
    c0=$(commit_c0)
    fake_current "$c0"
    ssh_deploy "$c0 auto"
    _te_expect 0 noop
    assert_eq $'step=fetch ok\nstep=preflight ok\nresult=0 noop' "$(cat "$T/out")" "строки статуса"
    _te_untouched
    assert_eq 0 "$(calls_count '^df ')" "сборки нет"
    _te_clean_exit
    assert_link_to "$BASE/current" "$c0"
    # Тот же SHA не в auto — отказ (перевыкатить тот же SHA нельзя).
    ssh_deploy "$c0 rollback"
    _te_expect 2 refused "rollback на текущий"
    _te_clean_exit
    return 0
}

t_exec_no_current_refused() {
    local c0
    c0=$(commit_c0)
    ssh_deploy "$c0 auto"
    _te_expect 2 refused
    assert_grep "$(_te_log)" 'нет current: выполните переход'
    assert_grep "$(_te_tg_all)" 'нет current: выполните переход'
    _te_untouched
    _te_clean_exit
    return 0
}

# --------------------------------------------------------------------------------------
# Шаг 1: чистота current
# --------------------------------------------------------------------------------------

t_exec_untracked_migration_in_current_refused() {
    _te_two
    mkdir -p "$BASE/current/newapp/migrations" || fail mkdir
    printf '# правка на сервере\n' >"$BASE/current/myprofile/migrations/0002_server_only.py"
    printf '# новая\n' >"$BASE/current/newapp/migrations/0001_initial.py"
    printf 'заметки\n' >"$BASE/current/notes.txt"
    ssh_deploy "$S1 auto"
    _te_expect 2 refused
    assert_grep "$(_te_log)" '\?\? myprofile/migrations/0002_server_only\.py'
    assert_grep "$(_te_log)" '\?\? newapp/migrations/0001_initial\.py'
    assert_grep "$(_te_tg_all)" '\?\? myprofile/migrations/0002_server_only\.py'
    assert_grep "$(_te_tg_all)" '\?\? newapp/migrations/0001_initial\.py'
    assert_no_grep "$(_te_tg_all)" 'notes\.txt'
    assert_eq 0 "$(calls_count '^df ')" "до сборки не дошло"
    _te_untouched
    _te_clean_exit
    # Неотслеживаемый файл вне migrations/ не мешает: выкат проходит.
    rm -rf "$BASE/current/myprofile/migrations/0002_server_only.py" "$BASE/current/newapp"
    ssh_deploy "$S1 auto"
    _te_expect 0 deployed "только notes.txt"
    assert_link_to "$BASE/current" "$S1"
    return 0
}

t_exec_modified_tracked_file_refused() {
    _te_two
    printf '\nmsgid "Правка"\nmsgstr "Правка"\n' >>"$(_te_po)"
    ssh_deploy "$S1 auto"
    _te_expect 2 refused
    assert_grep "$(_te_log)" 'M locale/ru/LC_MESSAGES/django\.po'
    assert_grep "$(_te_tg_all)" 'M locale/ru/LC_MESSAGES/django\.po'
    assert_grep "$(_te_tg_all)" 'перенесите изменения в git или откатите их'
    assert_eq 0 "$(calls_count '^df ')"
    _te_untouched
    _te_clean_exit
    assert_link_to "$BASE/current" "$C0"
    return 0
}

t_exec_rollback_dirty_tree_not_refused() {
    local c0 s1
    c0=$(commit_c0)
    s1=$(commit "s1" docs/1.txt=1)
    fake_current "$s1"
    _te_deployed "$c0"
    printf '\n# правка\n' >>"$(_te_po)"
    ssh_deploy "$c0 rollback"
    # Грязное дерево current не мешает откату: сборка и переключение.
    _te_expect 0 rolled-back-to-target "грязное дерево — только предупреждение"
    assert_eq 1 "$(calls_count "^df -Pk $BASE\$")" "сборка вызвала df"
    assert_eq 'step=build ok' "$(grep '^step=build' "$T/out")" "сборка"
    assert_grep "$(_te_tg_all)" 'предупреждение: в current изменены файлы'
    assert_grep "$(_te_tg_all)" 'M locale/ru/LC_MESSAGES/django\.po'
    _te_no_db
    _te_clean_exit
    assert_link_to "$BASE/current" "$c0"
    return 0
}

# --------------------------------------------------------------------------------------
# Шаг 3: направление
# --------------------------------------------------------------------------------------

t_exec_auto_backwards_refused() {
    local c0 s1
    c0=$(commit_c0)
    s1=$(commit "s1" docs/1.txt=1)
    fake_current "$s1"
    ssh_deploy "$c0 auto"
    _te_expect 2 refused
    assert_grep "$(_te_log)" 'не новее текущего'
    assert_grep "$(_te_tg_all)" 'не новее текущего'
    assert_eq 0 "$(calls_count '^df ')"
    _te_untouched
    _te_clean_exit
    assert_link_to "$BASE/current" "$s1"
    return 0
}

t_exec_rollback_forward_refused() {
    _te_two
    ssh_deploy "$S1 rollback"
    _te_expect 2 refused
    assert_grep "$(_te_log)" 'rollback только назад'
    assert_eq 0 "$(calls_count '^df ')"
    _te_untouched
    _te_clean_exit
    return 0
}

t_exec_neither_ancestor_nor_descendant_refused() {
    local c0 s1 s1b w="$T/work"
    c0=$(commit_c0)
    s1=$(commit "s1" docs/1.txt=1)
    fake_current "$s1"
    # История origin переписана: main = C0 + другой коммит (push --force).
    _q git -C "$w" reset -q --hard "$c0"
    mkdir -p "$w/docs" || fail mkdir
    printf 'другое\n' >"$w/docs/1b.txt"
    _q git -C "$w" add -A
    _q git -C "$w" commit -q -m "s1b: переписано"
    _q git -C "$w" push -q --force origin HEAD:refs/heads/main
    s1b=$(git -C "$w" rev-parse HEAD)
    ssh_deploy "$s1b auto"
    _te_expect 2 refused
    assert_grep "$(_te_log)" 'ни потомок, ни предок текущего'
    assert_eq 0 "$(calls_count '^df ')"
    _te_untouched
    _te_clean_exit
    return 0
}

_te_branch_commits() {
    commit "ветка: 1" docs/b1.txt=1 >/dev/null
    commit "ветка: 2" docs/b2.txt=2 >/dev/null
}

t_exec_auto_non_first_parent_refused() {
    local c0 m tip
    c0=$(commit_c0)
    fake_current "$c0"
    m=$(merge_branch "Merge PR" _te_branch_commits)
    tip=$(branch_tip)
    ssh_deploy "$tip auto"
    _te_expect 2 refused
    assert_grep "$(_te_log)" 'промежуточный коммит PR — не цель выката'
    assert_grep "$(_te_tg_all)" 'промежуточный коммит PR — не цель выката'
    assert_eq 0 "$(calls_count '^df ')"
    _te_untouched
    _te_clean_exit
    # Сам merge-коммит (first-parent) — цель выката.
    ssh_deploy "$m auto"
    _te_expect 0 deployed "merge-коммит"
    assert_link_to "$BASE/current" "$m"
    return 0
}

t_exec_local_emergency_same_checks() {
    local c0 tip
    c0=$(commit_c0)
    fake_current "$c0"
    merge_branch "Merge PR" _te_branch_commits >/dev/null
    tip=$(branch_tip)
    local_deploy "$tip" auto
    _te_expect 2 refused "локальный аварийный запуск"
    assert_grep "$(_te_log)" 'промежуточный коммит PR — не цель выката'
    _te_untouched
    _te_clean_exit
    return 0
}

t_exec_rollback_not_in_deployed_refused() {
    local c0 s1 s2
    c0=$(commit_c0)
    s1=$(commit "s1" docs/1.txt=1)
    s2=$(commit "s2" docs/2.txt=2)
    fake_current "$s2"
    _te_deployed "$c0"
    ssh_deploy "$s1 rollback"
    _te_expect 2 refused
    assert_grep "$(_te_log)" 'этот коммит не выкатывался успешно'
    assert_grep "$(_te_tg_all)" 'этот коммит не выкатывался успешно'
    assert_eq 0 "$(calls_count '^df ')"
    _te_untouched
    _te_clean_exit
    # Из deployed — можно.
    ssh_deploy "$c0 rollback"
    _te_expect 0 rolled-back-to-target "C0 в deployed"
    assert_link_to "$BASE/current" "$c0"
    return 0
}

t_exec_rollback_through_barrier_refused() {
    local c0 s1 s2
    c0=$(commit_c0)
    s1=$(commit "s1: релиз с остановкой" docs/1.txt=1)
    s2=$(commit "s2" docs/2.txt=2)
    fake_current "$s2"
    _te_deployed "$c0" "$s1"
    printf '%s\n' "$s1" >>"$BASE/state/barriers"
    ssh_deploy "$c0 rollback"
    _te_expect 2 refused
    assert_grep "$(_te_log)" 'откат через релиз с остановкой невозможен \(схема или пакеты несовместимы\), восстановление из дампа вручную'
    assert_grep "$(_te_tg_all)" 'откат через релиз с остановкой невозможен'
    assert_eq 0 "$(calls_count '^df ')"
    _te_untouched
    _te_clean_exit
    # На сам барьер (не строгий предок) — можно.
    ssh_deploy "$s1 rollback"
    _te_expect 0 rolled-back-to-target "на барьер"
    assert_link_to "$BASE/current" "$s1"
    return 0
}

t_exec_rollback_through_destructive_ok_refused() {
    local c0 d1 appr
    c0=$(commit_c0)
    appr="$(cat "$T/work/deploy/migration_approvals.txt")"$'\n'"myprofile.0002_drop_col destructive-ok удаление колонки"
    d1=$(commit "d1: разрушающая миграция" \
        "myprofile/migrations/0002_drop_col.py=# удаление колонки" \
        "deploy/migration_approvals.txt=$appr" \
        "deploy/manual/2026-12-15-drop.txt=Шаги: проверить выгрузку")
    fake_current "$d1"
    _te_deployed "$c0"
    ssh_deploy "$c0 rollback"
    _te_expect 2 refused
    assert_grep "$(_te_log)" 'откат через релиз с остановкой невозможен \(схема или пакеты несовместимы\), восстановление из дампа вручную'
    assert_eq 0 "$(calls_count '^df ')"
    _te_untouched
    _te_clean_exit
    return 0
}

# --------------------------------------------------------------------------------------
# Шаг 4: задержка ручных релизов
# --------------------------------------------------------------------------------------

t_exec_hold_on_manual_file() {
    local c0 m1
    c0=$(commit_c0)
    fake_current "$c0"
    m1=$(commit "m1: ручной релиз" "deploy/manual/2026-12-15-x.txt=Шаг 1: выгрузить отчёт вручную")
    ssh_deploy "$m1 auto"
    _te_expect 5 held
    assert_grep "$(_te_tg_all)" 'Шаг 1: выгрузить отчёт вручную'
    assert_grep "$(_te_tg_all)" 'deploy/manual/2026-12-15-x\.txt'
    assert_grep "$(_te_tg_all)" 'Run workflow mode=prepare → ваши шаги → mode=finish \(или mode=abort\)'
    assert_eq 0 "$(calls_count '^df ')" "задержан до сборки"
    _te_untouched
    _te_clean_exit
    assert_link_to "$BASE/current" "$c0"
    return 0
}

t_exec_hold_next_push_not_bypassing() {
    local c0 m1 s2
    c0=$(commit_c0)
    fake_current "$c0"
    m1=$(commit "m1: ручной релиз" "deploy/manual/2026-12-15-x.txt=Шаг 1")
    ssh_deploy "$m1 auto"
    _te_expect 5 held "m1"
    s2=$(commit "s2: без manual" docs/2.txt=2)
    ssh_deploy "$s2 auto"
    _te_expect 5 held "следующий пуш"
    assert_eq 0 "$(calls_count '^df ')"
    _te_untouched
    _te_clean_exit
    return 0
}

t_exec_rollback_deleting_manual_file_not_held() {
    local c0 m1 s2
    c0=$(commit_c0)
    m1=$(commit "m1: ручной" "deploy/manual/2026-12-15-x.txt=Шаг 1")
    s2=$(commit "s2: убрать файл" "deploy/manual/2026-12-15-x.txt=@del")
    fake_current "$s2"
    _te_deployed "$c0" "$m1"
    # Назад s2 → m1: в diff s2..m1 файл «добавлен», но задержка — только вперёд и в auto.
    ssh_deploy "$m1 rollback"
    _te_expect 0 rolled-back-to-target
    assert_link_to "$BASE/current" "$m1"
    _te_no_db
    _te_clean_exit
    return 0
}

t_exec_hold_template_change_ignored() {
    local c0 t1
    c0=$(commit_c0)
    fake_current "$c0"
    t1=$(commit "t1: шаблон" "deploy/manual/TEMPLATE.txt=Шаблон ручных шагов")
    ssh_deploy "$t1 auto"
    # Выкат проходит целиком (план пуст: backup и migrate — skip).
    _te_expect 0 deployed "TEMPLATE.txt не задерживает"
    assert_eq $'step=fetch ok\nstep=preflight ok\nstep=direction ok\nstep=hold ok\nstep=build ok\nstep=check-migrations ok\nstep=plan ok\nstep=backup skip\nstep=migrate skip\nstep=switch ok\nstep=restart ok\nstep=schedules ok\nstep=health ok\nstep=cleanup ok\nresult=0 deployed' \
        "$(cat "$T/out")" "строки статуса"
    assert_grep "$(_te_tg_all)" '9\.9\.0'
    assert_grep "$(_te_tg_all)" "${t1:0:7}"
    assert_grep "$(_te_tg_all)" '• t1: шаблон'
    assert_no_grep "$(_te_tg_all)" 'обёртка на сервере устарела'
    _te_no_db
    _te_clean_exit
    assert_link_to "$BASE/current" "$t1"
    return 0
}

t_exec_hold_destructive_ok_without_manual() {
    local c0 r1 d2 appr
    c0=$(commit_c0)
    fake_current "$c0"
    # reviewed — не задерживает.
    appr="$(cat "$T/work/deploy/migration_approvals.txt")"$'\n'"myprofile.0002_idx reviewed индекс просмотрен"
    r1=$(commit "r1: reviewed" "myprofile/migrations/0002_idx.py=# индекс" "deploy/migration_approvals.txt=$appr")
    ssh_deploy "$r1 auto"
    _te_expect 0 deployed "reviewed не задерживает"
    # Миграция r1 прошла шаг миграций (бэкап и migrate), затем переключение.
    assert_eq 1 "$(calls_count '^pg_dump ')" "бэкап r1"
    assert_eq 1 "$(calls_count 'manage\.py migrate --noinput$')" "migrate r1"
    : >"$STUB_DIR/calls.log"
    # destructive-ok без deploy/manual/ (относительно выкаченного r1) — задерживает (до сборки и БД).
    appr+=$'\n'"myprofile.0003_drop destructive-ok удаление колонки"
    d2=$(commit "d2: destructive-ok" "myprofile/migrations/0003_drop.py=# удаление" "deploy/migration_approvals.txt=$appr")
    ssh_deploy "$d2 auto"
    _te_expect 5 held "destructive-ok"
    assert_grep "$(_te_tg_all)" 'myprofile\.0003_drop'
    assert_grep "$(_te_tg_all)" 'Run workflow mode=prepare → ваши шаги → mode=finish \(или mode=abort\)'
    _te_untouched
    _te_clean_exit
    return 0
}

# _te_text N — N пронумерованных строк (содержимое, похожее при правке: git видит переименование).
_te_text() {
    local i
    for ((i = 1; i <= $1; i++)); do
        printf 'Строка %s ручного шага: проверить выгрузку отчётов и журнал\n' "$i"
    done
}

t_exec_hold_renamed_manual_file() {
    local c0 m0 r1 body
    c0=$(commit_c0)
    body=$(_te_text 12)
    m0=$(commit "m0: старый ручной файл" "deploy/manual/2026-01-01-old.txt=$body")
    fake_current "$m0"
    _te_deployed "$c0"
    # git mv + правка: в diff это R (переименование), а не A/M.
    r1=$(commit "r1: переименован и правлен" "deploy/manual/2026-01-01-old.txt=@del" \
        "deploy/manual/2026-12-16-new.txt=$body"$'\n'"Новый шаг: перезапустить отчёты")
    grep -q '^R' < <(git -C "$T/work" diff --name-status "$m0" "$r1" -- deploy/manual/) ||
        fail "стенд: git не увидел переименования ($(git -C "$T/work" diff --name-status "$m0" "$r1" -- deploy/manual/))"
    ssh_deploy "$r1 auto"
    _te_expect 5 held "переименованный файл deploy/manual/"
    assert_grep "$(_te_tg_all)" 'Новый шаг: перезапустить отчёты'
    assert_eq 0 "$(calls_count '^df ')"
    _te_untouched
    _te_clean_exit
    return 0
}

t_exec_hold_renamed_destructive_migration() {
    local c0 m0 r1 body appr
    c0=$(commit_c0)
    body="# миграция"$'\n'"$(_te_text 12)"
    m0=$(commit "m0: миграция" "myprofile/migrations/0002_old_name.py=$body")
    fake_current "$m0"
    _te_deployed "$c0"
    appr="$(cat "$T/work/deploy/migration_approvals.txt")"$'\n'"myprofile.0002_new_name destructive-ok удаление колонки"
    r1=$(commit "r1: миграция переименована" "myprofile/migrations/0002_old_name.py=@del" \
        "myprofile/migrations/0002_new_name.py=$body"$'\n'"# правка" "deploy/migration_approvals.txt=$appr")
    grep -q '^R' < <(git -C "$T/work" diff --name-status "$m0" "$r1" -- myprofile/migrations/) ||
        fail "стенд: git не увидел переименования миграции"
    ssh_deploy "$r1 auto"
    _te_expect 5 held "переименованная миграция с destructive-ok"
    assert_grep "$(_te_tg_all)" 'myprofile\.0002_new_name'
    _te_untouched
    _te_clean_exit
    return 0
}

# Миграция без числового префикса (Django: любой migrations/*.py, кроме «_…»/«~…»).
_te_noprefix_commit() {
    local appr
    appr="$(cat "$T/work/deploy/migration_approvals.txt")"$'\n'"myprofile.drop_legacy destructive-ok удаление таблицы"
    commit "d1: drop_legacy" "myprofile/migrations/drop_legacy.py=# удаление" "deploy/migration_approvals.txt=$appr"
}

t_exec_hold_destructive_ok_migration_without_numeric_prefix() {
    local c0 h1 d1 appr
    c0=$(commit_c0)
    fake_current "$c0"
    # «_helper.py» — не миграция: отметка для него ничего не задерживает.
    appr="$(cat "$T/work/deploy/migration_approvals.txt")"$'\n'"myprofile._helper destructive-ok не миграция"
    h1=$(commit "h1: помощник" "myprofile/migrations/_helper.py=# помощник" "deploy/migration_approvals.txt=$appr")
    ssh_deploy "$h1 auto"
    _te_expect 0 deployed "_helper.py — не миграция"
    : >"$STUB_DIR/calls.log"
    d1=$(_te_noprefix_commit)
    ssh_deploy "$d1 auto"
    _te_expect 5 held "drop_legacy.py"
    assert_grep "$(_te_tg_all)" 'myprofile\.drop_legacy'
    _te_untouched
    _te_clean_exit
    return 0
}

t_exec_rollback_through_destructive_ok_without_numeric_prefix_refused() {
    local c0 d1
    c0=$(commit_c0)
    d1=$(_te_noprefix_commit)
    fake_current "$d1"
    _te_deployed "$c0"
    ssh_deploy "$c0 rollback"
    _te_expect 2 refused
    assert_grep "$(_te_log)" 'откат через релиз с остановкой невозможен \(схема или пакеты несовместимы\), восстановление из дампа вручную'
    assert_eq 0 "$(calls_count '^df ')"
    _te_untouched
    _te_clean_exit
    return 0
}

# --------------------------------------------------------------------------------------
# Сигналы
# --------------------------------------------------------------------------------------

t_exec_hup_ignored() {
    _te_two
    STUB_SIGNAL_ON=df STUB_SIGNAL=HUP STUB_SIGNAL_SLEEP=1 ssh_deploy "$S1 auto"
    # HUP не прерывает: выкат доходит до конца.
    _te_expect 0 deployed "HUP игнорируется"
    assert_eq 'step=build ok' "$(grep '^step=build' "$T/out")" "сборка доработала после HUP"
    assert_eq 'step=migrate skip' "$(grep '^step=migrate' "$T/out")" "шаг миграций пройден после HUP"
    assert_eq 'step=health ok' "$(grep '^step=health' "$T/out")" "проверка жизни после HUP"
    assert_file "$BASE/releases/$S1/REVISION"
    assert_eq 1 "$(calls_count '^SIGNAL HUP pid=[0-9]+ ')" "HUP отправлен исполнителю"
    assert_link_to "$BASE/current" "$S1"
    assert_eq "$C0"$'\n'"$S1" "$(cat "$BASE/state/deployed")" "state/deployed"
    _te_no_db
    _te_clean_exit
    return 0
}

t_exec_term_finishes_step_writes_inprogress() {
    _te_two
    STUB_SIGNAL_ON=df STUB_SIGNAL=TERM STUB_SIGNAL_SLEEP=1 ssh_deploy "$S1 auto"
    # TERM во время df: команда доработала, дальше сборка не идёт (check_term) → 4 interrupted.
    # Так и после Задачи 12 (TERM до конца выката — всегда interrupted, без отката).
    _te_expect 4 interrupted
    assert_eq 1 "$(calls_count '^SIGNAL TERM pid=[0-9]+ ')" "TERM отправлен исполнителю"
    assert_eq 1 "$(calls_count "^df -Pk $BASE\$")" "шаг df доработал"
    assert_eq 0 "$(calls_count '^(python3|venv-python) ')" "после TERM сборка не продолжалась"
    assert_file "$BASE/state/inprogress"
    assert_eq build "$(state_value inprogress step)"
    assert_eq "$S1" "$(state_value inprogress sha)"
    assert_eq "$C0" "$(state_value inprogress previous)"
    assert_eq auto "$(state_value inprogress mode)"
    assert_eq "$S1" "$(state_value inprogress executor_sha)"
    [[ $(state_value inprogress runid) =~ ^[0-9]{14}-[0-9a-f]{6}$ ]] || fail "runid в inprogress"
    assert_grep "$(_te_log)" 'прерван сигналом TERM на шаге build'
    _te_untouched
    assert_link_to "$BASE/current" "$C0"
    flock -n "$BASE/state/lock" true || fail "блокировка не освобождена"
    return 0
}

# --------------------------------------------------------------------------------------
# Итоговое сообщение
# --------------------------------------------------------------------------------------

t_exec_wrapper_outdated_line() {
    _te_two
    cp "$WRAPPER" "$T/wrapper-old" || fail cp
    printf '# старая версия\n' >>"$T/wrapper-old"
    conf_set WRAPPER "$T/wrapper-old"
    ssh_deploy "$S1 auto"
    _te_expect 0 deployed
    assert_grep "$(_te_tg_all)" 'обёртка на сервере устарела — переустановите \(SETUP\.txt, раздел «Обёртка»\)'
    return 0
}

# --------------------------------------------------------------------------------------
# Каркас: блокировка, уборка state/, порядок шагов
# --------------------------------------------------------------------------------------

t_exec_lock_busy_and_existing_inprogress() {
    local c0 runid=20261215120000-abcdef
    c0=$(commit_c0)
    fake_current "$c0"
    # Блокировка занята: исполнитель (напрямую) — result=2 busy, ничего не пишет.
    mkdir -p "$BASE/state/run/$runid/deploy" || fail mkdir
    exec 8>>"$BASE/state/lock"
    flock -n 8 || fail "не взята блокировка теста"
    bash "$REPO_ROOT/deploy/deploy.sh" "$runid" "$c0" auto </dev/null >"$T/out" 2>"$T/err"
    assert_code 2 "busy"
    exec 8>&-
    assert_eq 'result=2 busy' "$(cat "$BASE/state/status.$runid")"
    assert_no_file "$BASE/state/inprogress"
    assert_no_file "$BASE/state/run/$runid"
    assert_eq '' "$(cat "$T/out")$(cat "$T/err")" "вывод исполнителя — только в журнал"
    # Мёртвый inprogress: не-abort не пишет поверх него.
    printf 'pid=1\nsha=%s\nprevious=%s\nmode=auto\nstep=migrate\nexecutor_sha=%s\nrunid=x\n' \
        "$c0" "$c0" "$c0" >"$BASE/state/inprogress"
    cp "$BASE/state/inprogress" "$T/inprogress.before"
    runid=20261215120001-abcdef
    bash "$REPO_ROOT/deploy/deploy.sh" "$runid" "$c0" auto </dev/null >"$T/out" 2>"$T/err"
    assert_code 2 "есть inprogress"
    assert_eq 'result=2 refused' "$(cat "$BASE/state/status.$runid")"
    cmp -s "$T/inprogress.before" "$BASE/state/inprogress" || fail "inprogress изменён"
    # Разбирает его только abort (Задача 13): шаг до переключения — релиз sha (здесь он же
    # current) не удаляется, current не трогается, inprogress удалён.
    runid=20261215120002-abcdef
    bash "$REPO_ROOT/deploy/deploy.sh" "$runid" "$c0" abort </dev/null >"$T/out" 2>"$T/err"
    assert_code 0 "abort"
    assert_eq 'result=0 aborted' "$(grep '^result=' "$BASE/state/status.$runid")"
    assert_no_file "$BASE/state/inprogress"
    assert_link_to "$BASE/current" "$c0"
    assert_eq '' "$(cat "$T/out")$(cat "$T/err")" "вывод abort — только в журнал"
    return 0
}

t_exec_housekeeping() {
    local c0 i own n
    c0=$(commit_c0)
    fake_current "$c0"
    mkdir -p "$BASE/state/run/20260101000000-aaaaaa" "$BASE/state/run/20261215000000-bbbbbb" || fail mkdir
    touch -d '2 days ago' "$BASE/state/run/20260101000000-aaaaaa"
    for i in $(seq 10 34); do
        printf 'result=0 deployed\n' >"$BASE/state/status.202612010000$i-abcdef"
    done
    printf 'sha=x\n' >"$BASE/state/qcheck.20260101000000-aaaaaa"
    touch -d '3 days ago' "$BASE/state/qcheck.20260101000000-aaaaaa"
    printf 'sha=x\n' >"$BASE/state/qcheck.20261215000000-bbbbbb"
    ssh_deploy "$c0 auto"
    _te_expect 0 noop
    assert_no_file "$BASE/state/run/20260101000000-aaaaaa"
    assert_file "$BASE/state/run/20261215000000-bbbbbb"
    assert_no_file "$BASE/state/qcheck.20260101000000-aaaaaa"
    assert_file "$BASE/state/qcheck.20261215000000-bbbbbb"
    n=$(find "$BASE/state" -maxdepth 1 -name 'status.*' | wc -l)
    assert_eq 20 "$n" "хранятся 20 последних status.*"
    assert_no_file "$BASE/state/status.20261201000015-abcdef"
    assert_file "$BASE/state/status.20261201000016-abcdef"
    own=$(sed -n 's/^systemd-run .*--unit=cargointer-deploy-\([0-9]\{14\}-[0-9a-f]\{6\}\) .*/\1/p' \
        "$STUB_DIR/calls.log" | tail -n 1)
    assert_file "$BASE/state/status.$own"
    return 0
}

t_exec_step_at_or_after_switch() {
    (
        # shellcheck source=deploy/lib/common.sh
        . "$REPO_ROOT/deploy/lib/common.sh"
        for s in switch restart schedules health rollback cleanup; do
            step_at_or_after_switch "$s" || { echo "ожидалось «после»: $s"; exit 1; }
        done
        for s in fetch preflight direction hold build check-migrations plan backup stop-services \
            migrate abort nonsense ''; do
            if step_at_or_after_switch "$s"; then echo "ожидалось «до»: $s"; exit 1; fi
        done
    ) >"$T/steps.out" 2>&1 || fail "step_at_or_after_switch: $(_short "$T/steps.out")"
    return 0
}

# --------------------------------------------------------------------------------------
# env_get: исполнитель и обёртка разбирают .env одинаково
# --------------------------------------------------------------------------------------

# _te_extract FILE NAME... — определения функций NAME (от «NAME() {» до «}» в начале строки)
# и строки «readonly ENV_…» из FILE.
_te_extract() {
    local file=$1
    shift
    awk -v names=" $* " '
        /^readonly ENV_/ { print; next }
        !inside && match($0, /^[a-z_]+\(\) \{$/) {
            n = substr($0, 1, index($0, "(") - 1)
            if (index(names, " " n " ")) { inside = 1 }
        }
        inside { print; if ($0 == "}") inside = 0 }
    ' "$file"
}

t_exec_env_get_matches_wrapper() {
    local env="$T/tricky.env" names n
    printf '%s\r\n' \
        '# комментарий' \
        'export EXP_VAR=exported' \
        'SPACED = around' \
        'COMMENTED=value # комментарий' \
        'HASH_NOSPACE=a#b' \
        'DQ="quoted # not comment"' \
        "SQ='single quoted'" \
        'ESC="say \"hi\""' \
        'DQ_TRAIL="abc" # хвост' \
        '   INDENTED=yes' \
        'DUP=first' \
        'DUP=second' \
        'EMPTY=' \
        'TOKEN="tok-en 1"' >"$env"
    printf 'NO_NL=last' >>"$env"
    names='EXP_VAR SPACED COMMENTED HASH_NOSPACE DQ SQ ESC DQ_TRAIL INDENTED DUP EMPTY TOKEN NO_NL MISSING'
    _te_extract "$REPO_ROOT/deploy/cargointer-deploy" unescape_dq unescape_sq env_parse_line env_get >"$T/wrapper-env.sh"
    grep -q '^env_get() {$' "$T/wrapper-env.sh" || fail "env_get не извлечён из обёртки"
    # Копия дословная (keep in sync): тексты функций и регулярных выражений совпадают.
    _te_extract "$REPO_ROOT/deploy/lib/common.sh" unescape_dq unescape_sq env_parse_line env_get >"$T/exec-env.sh"
    cmp -s "$T/wrapper-env.sh" "$T/exec-env.sh" ||
        fail "разбор .env в common.sh не совпадает с обёрткой: $(diff "$T/wrapper-env.sh" "$T/exec-env.sh" | head -n 5)"
    (
        # shellcheck source=/dev/null  # извлечено из обёртки выше
        . "$T/wrapper-env.sh"
        ENV_FILE=$env
        for n in $names; do printf '%s=[%s]\n' "$n" "$(env_get "$n")"; done
    ) >"$T/env-wrapper.out" 2>&1
    (
        # shellcheck source=deploy/lib/common.sh
        . "$REPO_ROOT/deploy/lib/common.sh"
        ENV_FILE=$env
        for n in $names; do printf '%s=[%s]\n' "$n" "$(env_get "$n")"; done
    ) >"$T/env-exec.out" 2>&1
    cmp -s "$T/env-wrapper.out" "$T/env-exec.out" ||
        fail "env_get расходится: обёртка: $(_short "$T/env-wrapper.out"); исполнитель: $(_short "$T/env-exec.out")"
    assert_eq 'EXP_VAR=[exported]
SPACED=[around]
COMMENTED=[value]
HASH_NOSPACE=[a#b]
DQ=[quoted # not comment]
SQ=[single quoted]
ESC=[say "hi"]
DQ_TRAIL=[abc]
INDENTED=[yes]
DUP=[second]
EMPTY=[]
TOKEN=[tok-en 1]
NO_NL=[last]
MISSING=[]' "$(cat "$T/env-exec.out")" "значения env_get"
    return 0
}
