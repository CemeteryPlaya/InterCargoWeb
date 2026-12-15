#!/usr/bin/env bash
# Раннер bash-стенда выката.
#
#   bash deploy/tests/test_deploy.sh [ШАБЛОН]
#
# Подключает deploy/tests/lib.sh и deploy/tests/t_*.sh, выполняет функции t_*, чьё имя
# совпадает с ШАБЛОНОМ (ERE, по умолчанию — все), каждую в своём процессе bash (под
# timeout) и своём временном мире (world_new). Печатает «PASS <имя>» или
# «FAIL <имя>: <причина>» (+ хвост вывода теста с отступом), в конце «ALL <N> PASSED»
# (выход 0) или «<K> of <N> FAILED» (выход 1).
#
# Переменные: TEST_TIMEOUT (с, по умолчанию 300) — предел на тест; KEEP_WORLD=1 — не
# удалять мир теста ($T печатается в выводе теста); VERBOSE=1 — печатать весь вывод упавших.
#
# Только Linux (нужны flock, setsid, настоящие символические ссылки). На Windows — в Docker:
#   docker run --rm -v "D:\cargo\InterCargoWeb:/src:ro" ubuntu:24.04 bash -c \
#     "apt-get update -qq && apt-get install -y -qq git shellcheck >/dev/null && \
#      git config --global --add safe.directory '*' && cd /src && bash deploy/tests/test_deploy.sh"
set -Eeuo pipefail

TESTS_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export TESTS_DIR

load_tests() {
    local f
    # shellcheck source=deploy/tests/lib.sh
    . "$TESTS_DIR/lib.sh"
    for f in "$TESTS_DIR"/t_*.sh; do
        [[ -f $f ]] || continue
        # shellcheck source=/dev/null  # набор t_*.sh известен только во время выполнения
        . "$f"
    done
}

# Один тест в текущем процессе: мир, функция, уборка.
run_one() {
    local name=$1
    load_tests
    declare -F "$name" >/dev/null || {
        echo "нет функции $name" >&2
        exit 1
    }
    # Тела тестов — без errexit: коды проверяют assert_code и т.п.; провал фикстуры или
    # утверждения завершает тест через fail (в том числе из подоболочки — сигналом USR1).
    set +eE
    set -u -o pipefail
    TEST_MAIN_PID=$$
    trap 'exit 1' USR1
    trap 'world_cleanup' EXIT
    world_new
    "$name"
    exit $?
}

check_platform() {
    local missing=() c
    case $(uname -s) in
        Linux) ;;
        *)
            echo "стенд выполняется только в Linux (flock, setsid, ln -s); на Windows — в Docker, см. шапку $0" >&2
            exit 1
            ;;
    esac
    for c in git flock setsid timeout mkfifo stat; do
        command -v "$c" >/dev/null || missing+=("$c")
    done
    if ((${#missing[@]})); then
        echo "не найдены команды: ${missing[*]}" >&2
        exit 1
    fi
}

main() {
    local pattern=${1-} name names=() run_dir log ff rc reason total=0 failed=0
    check_platform
    load_tests
    while read -r _ _ name; do
        [[ $name == t_* ]] || continue
        if [[ -z $pattern || $name =~ $pattern ]]; then
            names+=("$name")
        fi
    done < <(declare -F)
    if ((${#names[@]} == 0)); then
        echo "нет тестов по шаблону «$pattern»" >&2
        exit 1
    fi

    run_dir=$(mktemp -d "${TMPDIR:-/tmp}/deploy-tests.XXXXXX")
    trap 'rm -rf "$run_dir"' EXIT
    for name in "${names[@]}"; do
        total=$((total + 1))
        log="$run_dir/$name.log"
        ff="$run_dir/$name.fail"
        rc=0
        TEST_FAIL_FILE="$ff" timeout -k 10 "${TEST_TIMEOUT:-300}" \
            bash "$TESTS_DIR/test_deploy.sh" --run-one "$name" </dev/null >"$log" 2>&1 || rc=$?
        if ((rc == 0)) && [[ ! -s $ff ]]; then
            echo "PASS $name"
            continue
        fi
        failed=$((failed + 1))
        if ((rc == 124 || rc == 137)) && [[ ! -s $ff ]]; then
            reason="таймаут ${TEST_TIMEOUT:-300} с"
        elif [[ -s $ff ]]; then
            reason=$(head -n 1 "$ff")
        else
            reason=$(tail -n 1 "$log")
            reason="выход $rc${reason:+: $reason}"
        fi
        echo "FAIL $name: $reason"
        if [[ ${VERBOSE-} == 1 ]]; then
            sed 's/^/    | /' "$log"
        else
            tail -n 15 "$log" | sed 's/^/    | /'
        fi
    done

    if ((failed == 0)); then
        echo "ALL $total PASSED"
        exit 0
    fi
    echo "$failed of $total FAILED"
    exit 1
}

if [[ ${1-} == --run-one ]]; then
    run_one "$2"
fi
main "$@"
