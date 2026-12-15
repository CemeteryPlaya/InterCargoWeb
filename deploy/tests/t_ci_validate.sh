#!/usr/bin/env bash
# Тесты deploy/ci_validate.sh — задача validate workflow .github/workflows/ci.yml (Задача 14).
# Раннер: bash deploy/tests/test_deploy.sh ci_validate
#
# shellcheck disable=SC2016  # '$(id)', '`id`' — намеренно нераскрытые вводы-инъекции

readonly _CV_HEAD=1111111111111111111111111111111111111111
readonly _CV_SHA=2222222222222222222222222222222222222222
readonly _CV_BASE=3333333333333333333333333333333333333333
readonly _CV_ZERO=0000000000000000000000000000000000000000
readonly _CV_HEX=abcdef0123456789abcdef0123456789abcdef01

# _cv_run [VAR=значение]... — ci_validate.sh с чистыми входами (только переданные VAR);
# stdout → $T/out, stderr → $T/err, $GITHUB_OUTPUT = $T/gh_output (создаётся пустым);
# возвращает код выхода.
_cv_run() {
    local rc=0
    : >"$T/gh_output"
    env -u EVENT_NAME -u INPUT_SHA -u INPUT_MODE -u HEAD_SHA -u PR_BASE_SHA -u PUSH_BEFORE \
        GITHUB_OUTPUT="$T/gh_output" "$@" \
        bash "$REPO_ROOT/deploy/ci_validate.sh" </dev/null >"$T/out" 2>"$T/err" || rc=$?
    return "$rc"
}

# _cv_assert_outputs SHA MODE BASE — $GITHUB_OUTPUT ровно из трёх строк sha=, mode=, base=.
_cv_assert_outputs() {
    local want
    want=$(printf 'sha=%s\nmode=%s\nbase=%s' "$1" "$2" "$3")
    assert_eq "$want" "$(cat "$T/gh_output")" "GITHUB_OUTPUT"
    return 0
}

# _cv_assert_rejected DESC — выход 1 уже проверен; GITHUB_OUTPUT пуст, в выводе ::error::.
_cv_assert_rejected() {
    [[ ! -s $T/gh_output ]] || fail "GITHUB_OUTPUT не пуст ($1): $(_short "$T/gh_output")"
    cat "$T/out" "$T/err" >"$T/all"
    assert_grep "$T/all" '^::error::'
    return 0
}

# _cv_assert_not_echoed NEEDLE — введённая строка (каждая её непустая строка) не попала ни в
# stdout, ни в stderr.
_cv_assert_not_echoed() {
    local part
    cat "$T/out" "$T/err" >"$T/all"
    while IFS= read -r part || [[ -n $part ]]; do
        [[ -n $part ]] || continue
        if grep -qF -- "$part" "$T/all"; then
            fail "вывод содержит введённое значение «$part»: $(_short "$T/all")"
        fi
    done <<<"$1"
    return 0
}

t_ci_validate_dispatch_ok() {
    local mode
    for mode in auto prepare finish abort rollback; do
        _cv_run EVENT_NAME=workflow_dispatch INPUT_SHA="$_CV_SHA" INPUT_MODE="$mode" \
            HEAD_SHA="$_CV_HEAD" PR_BASE_SHA="$_CV_BASE" PUSH_BEFORE="$_CV_BASE"
        assert_code 0 "mode=$mode"
        _cv_assert_outputs "$_CV_SHA" "$mode" ''
    done
    return 0
}

t_ci_validate_empty_sha_means_head() {
    _cv_run EVENT_NAME=workflow_dispatch INPUT_SHA='' INPUT_MODE=rollback HEAD_SHA="$_CV_HEAD"
    assert_code 0
    _cv_assert_outputs "$_CV_HEAD" rollback ''
    # Ввод sha не передан вовсе — тоже голова.
    _cv_run EVENT_NAME=workflow_dispatch INPUT_MODE=auto HEAD_SHA="$_CV_HEAD"
    assert_code 0
    _cv_assert_outputs "$_CV_HEAD" auto ''
    return 0
}

t_ci_validate_injection_rejected() {
    local bad
    local -a bads=(
        'x; echo'
        '$(id)'
        '`id`'
        "$_CV_SHA"$'\n'"mode=rollback"
        "$_CV_SHA"$'\n'
        "${_CV_SHA:0:39}"
        "${_CV_SHA}0"
        "${_CV_HEX^^}"
        "${_CV_SHA:0:39}g"
        " $_CV_SHA"
        "main"
    )
    for bad in "${bads[@]}"; do
        _cv_run EVENT_NAME=workflow_dispatch INPUT_SHA="$bad" INPUT_MODE=auto HEAD_SHA="$_CV_HEAD"
        assert_code 1 "sha «${bad//$'\n'/\\n}»"
        _cv_assert_rejected "sha «${bad//$'\n'/\\n}»"
        _cv_assert_not_echoed "$bad"
    done
    # Части многострочного ввода тоже не выводятся, подстановки не выполняются.
    _cv_run EVENT_NAME=workflow_dispatch INPUT_SHA="x"$'\n'"::warning::pwned" INPUT_MODE=auto \
        HEAD_SHA="$_CV_HEAD"
    assert_code 1
    _cv_assert_rejected 'многострочный sha'
    _cv_assert_not_echoed 'pwned'
    _cv_run EVENT_NAME=workflow_dispatch INPUT_SHA='$(touch '"$T"'/owned)' INPUT_MODE=auto \
        HEAD_SHA="$_CV_HEAD"
    assert_code 1
    assert_no_file "$T/owned"
    # Плохая голова при пустом вводе (github.sha не бывает таким, но проверяется так же).
    _cv_run EVENT_NAME=workflow_dispatch INPUT_SHA='' INPUT_MODE=auto HEAD_SHA='x; echo'
    assert_code 1
    _cv_assert_rejected 'HEAD_SHA'
    _cv_assert_not_echoed 'x; echo'
    return 0
}

t_ci_validate_bad_mode_rejected() {
    local bad
    local -a bads=(
        'deploy'
        ''
        'AUTO'
        ' auto'
        'auto '
        $'auto\nsha=4444444444444444444444444444444444444444'
        'auto; id'
        '$(id)'
        'rollback*'
        'bootstrap'
        '--bootstrap'
    )
    for bad in "${bads[@]}"; do
        _cv_run EVENT_NAME=workflow_dispatch INPUT_SHA="$_CV_SHA" INPUT_MODE="$bad" HEAD_SHA="$_CV_HEAD"
        assert_code 1 "mode «${bad//$'\n'/\\n}»"
        _cv_assert_rejected "mode «${bad//$'\n'/\\n}»"
        # У многострочного — его вставленная последняя строка (первая, «auto», есть в списке
        # допустимых значений, который сообщение называет).
        _cv_assert_not_echoed "${bad##*$'\n'}"
    done
    # Ввод mode не передан вовсе (у choice по умолчанию auto, но пусто — отказ).
    _cv_run EVENT_NAME=workflow_dispatch INPUT_SHA="$_CV_SHA" HEAD_SHA="$_CV_HEAD"
    assert_code 1
    _cv_assert_rejected 'mode не задан'
    return 0
}

t_ci_validate_push_forces_auto() {
    _cv_run EVENT_NAME=push INPUT_MODE=rollback HEAD_SHA="$_CV_HEAD" PUSH_BEFORE="$_CV_BASE"
    assert_code 0
    _cv_assert_outputs "$_CV_HEAD" auto "$_CV_BASE"
    # У pull_request — тоже auto; вводы workflow_dispatch не учитываются (даже мусорные).
    _cv_run EVENT_NAME=pull_request INPUT_MODE='x; echo' INPUT_SHA="$_CV_SHA" \
        HEAD_SHA="$_CV_HEAD" PR_BASE_SHA="$_CV_BASE"
    assert_code 0
    _cv_assert_outputs "$_CV_HEAD" auto "$_CV_BASE"
    _cv_assert_not_echoed 'x; echo'
    return 0
}

t_ci_validate_zero_before_empty_base() {
    _cv_run EVENT_NAME=push HEAD_SHA="$_CV_HEAD" PUSH_BEFORE="$_CV_ZERO"
    assert_code 0
    _cv_assert_outputs "$_CV_HEAD" auto ''
    # Пустой before — тоже пропуск сравнения.
    _cv_run EVENT_NAME=push HEAD_SHA="$_CV_HEAD" PUSH_BEFORE=''
    assert_code 0
    _cv_assert_outputs "$_CV_HEAD" auto ''
    # Испорченный before — отказ (без значения в выводе).
    _cv_run EVENT_NAME=push HEAD_SHA="$_CV_HEAD" PUSH_BEFORE='x; echo'
    assert_code 1
    _cv_assert_rejected 'PUSH_BEFORE'
    _cv_assert_not_echoed 'x; echo'
    return 0
}

t_ci_validate_pr_base() {
    _cv_run EVENT_NAME=pull_request HEAD_SHA="$_CV_HEAD" PR_BASE_SHA="$_CV_BASE" PUSH_BEFORE="$_CV_SHA"
    assert_code 0
    _cv_assert_outputs "$_CV_HEAD" auto "$_CV_BASE"
    # У PR база обязательна и строго 40 hex.
    _cv_run EVENT_NAME=pull_request HEAD_SHA="$_CV_HEAD" PR_BASE_SHA=''
    assert_code 1
    _cv_assert_rejected 'пустой PR_BASE_SHA'
    _cv_run EVENT_NAME=pull_request HEAD_SHA="$_CV_HEAD" PR_BASE_SHA='$(id)'
    assert_code 1
    _cv_assert_rejected 'PR_BASE_SHA'
    _cv_assert_not_echoed '$(id)'
    return 0
}

t_ci_validate_unknown_event_rejected() {
    local ev
    for ev in '' schedule pull_request_target 'push; id'; do
        _cv_run EVENT_NAME="$ev" HEAD_SHA="$_CV_HEAD" PUSH_BEFORE="$_CV_BASE" PR_BASE_SHA="$_CV_BASE"
        assert_code 1 "событие «$ev»"
        _cv_assert_rejected "событие «$ev»"
        if [[ -n $ev ]]; then _cv_assert_not_echoed "$ev"; fi
    done
    # Без GITHUB_OUTPUT — отказ.
    env -u GITHUB_OUTPUT EVENT_NAME=push HEAD_SHA="$_CV_HEAD" \
        bash "$REPO_ROOT/deploy/ci_validate.sh" </dev/null >"$T/out" 2>"$T/err"
    assert_code 1 'нет GITHUB_OUTPUT'
    return 0
}
