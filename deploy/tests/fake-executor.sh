#!/usr/bin/env bash
# Поддельный исполнитель для тестов обёртки (Задачи 7–8). После use_fake_executor коммиты
# фикстур кладут его вместо deploy/deploy.sh (и метку deploy/fake-id). Обёртка запускает его
# как настоящий: /bin/bash <BASE>/state/run/<runid>/deploy/deploy.sh <runid> <sha> <mode>.
#
#   1. flock -n на state/lock (держит всю жизнь), иначе «result=2 busy» в status.<runid>, выход 2.
#   2. state/inprogress: pid, sha, previous (SHA current), mode, step, executor_sha (из
#      state/run/<runid>/args, если обёртка его туда записала), runid, fake_id.
#   3. calls.log: «fake-executor id=<fake-id> runid=<runid> sha=<sha> mode=<mode>».
#   4. Строки STUB_FAKE_STEPS (разделитель — «;» или перевод строки; пишутся как есть, так что
#      можно подмешать и «мусор») → status.<runid>; для строк «step=<имя> …» inprogress.step=<имя>.
#   5. Пауза STUB_FAKE_SLEEP с (по умолчанию 0; без дочерних процессов — kill -9 исполнителя
#      сразу освобождает блокировку).
#   6. «result=<STUB_FAKE_RESULT>» (по умолчанию «0 deployed»; только код — слово по умолчанию
#      для кода) → status.<runid>; inprogress удаляется, кроме «4 interrupted»; выход = код.
#   При выходе (не при SIGKILL) удаляет state/run/<runid>.
set -Eeuo pipefail

runid=${1:?runid} sha=${2:?sha} mode=${3:?mode}
conf=${CARGOINTER_DEPLOY_CONF:-/etc/cargointer-deploy.conf}
if [[ -n ${STUB_DIR-} && -f $STUB_DIR/lib.sh ]]; then
    # shellcheck source=/dev/null  # копия deploy/tests/lib.sh, её кладёт world_new
    . "$STUB_DIR/lib.sh"
else
    stub_knob() { if [[ -n ${!1+x} ]]; then printf '%s\n' "${!1}"; else printf '%s\n' "${2-}"; fi; }
    stub_log_line() { :; }
fi
BASE=$(grep -E '^BASE=' "$conf" | tail -n 1 | cut -d= -f2-)
state="$BASE/state"
status="$state/status.$runid"
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

exec 9>"$state/lock"
if ! flock -n 9; then
    printf 'result=2 busy\n' >>"$status"
    exit 2
fi
trap 'rm -rf "$state/run/$runid"' EXIT

previous=''
if [[ -L $BASE/current ]]; then
    previous=$(basename "$(readlink "$BASE/current")")
fi
executor_sha=''
if [[ -f $state/run/$runid/args ]]; then
    executor_sha=$(sed -n 's/^executor_sha=//p' "$state/run/$runid/args" | tail -n 1)
fi
fake_id=none
[[ -f $here/fake-id ]] && fake_id=$(<"$here/fake-id")

write_inprogress() { # STEP
    printf 'pid=%s\nsha=%s\nprevious=%s\nmode=%s\nstep=%s\nexecutor_sha=%s\nrunid=%s\nfake_id=%s\n' \
        "$$" "$sha" "$previous" "$mode" "$1" "$executor_sha" "$runid" "$fake_id" >"$state/inprogress.tmp"
    mv "$state/inprogress.tmp" "$state/inprogress"
}

# Пауза без дочернего процесса (иначе sleep унаследовал бы fd 9 с блокировкой).
pause() { # SECONDS
    local fifo="$state/.fake-sleep.$runid"
    rm -f "$fifo"
    mkfifo "$fifo"
    exec 8<>"$fifo"
    rm -f "$fifo"
    read -r -t "$1" -u 8 _ || true
    exec 8>&-
}

write_inprogress fetch
stub_log_line "fake-executor id=$fake_id runid=$runid sha=$sha mode=$mode"

steps=$(stub_knob STUB_FAKE_STEPS)
steps=${steps//;/$'\n'}
while IFS= read -r line; do
    [[ -n $line ]] || continue
    printf '%s\n' "$line" >>"$status"
    if [[ $line =~ ^step=([a-z-]+)[[:space:]] ]]; then
        write_inprogress "${BASH_REMATCH[1]}"
    fi
done <<<"$steps"

sleep_s=$(stub_knob STUB_FAKE_SLEEP 0)
if [[ $sleep_s != 0 ]]; then
    pause "$sleep_s"
fi

result=$(stub_knob STUB_FAKE_RESULT '0 deployed')
if [[ $result != *' '* ]]; then
    case $result in
        0) result='0 deployed' ;;
        2) result='2 refused' ;;
        3) result='3 not-deployed' ;;
        4) result='4 critical' ;;
        5) result='5 held' ;;
        6) result='6 prepared' ;;
        *) result="$result unknown" ;;
    esac
fi
printf 'result=%s\n' "$result" >>"$status"
if [[ $result != '4 interrupted' ]]; then
    rm -f "$state/inprogress"
fi
exit "${result%% *}"
