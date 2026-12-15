#!/usr/bin/env bash
# deploy/deploy.sh — исполнитель выката InterCargo (спека «Исполнитель»).
#
#   /bin/bash <BASE>/state/run/<runid>/deploy/deploy.sh <runid> <sha> <auto|rollback|abort|prepare|finish|bootstrap>
#
# Запускает обёртка cargointer-deploy: `systemd-run --user` (отвязан от SSH; KillMode=mixed —
# TERM получает только исполнитель), deploy/ извлечён `git archive` из коммита исполнителя,
# рядом state/run/<runid>/args (sha=, mode=, executor_sha=, runid=). Окружение: CARGOINTER_DEPLOY_CONF.
# bootstrap (переход, `cargointer-deploy --bootstrap <sha>`) обёртка запускает на переднем плане.
#
# Вывод — только state/status.<runid> (строки step=… / result=…, их печатает обёртка) и
# shared/logs/deploy.log. HUP игнорируется; TERM: текущая команда шага дорабатывает, затем
# 4 interrupted с сохранённым state/inprogress, без отката.
set -Eeuo pipefail

DEPLOY_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=deploy/lib/common.sh
. "$DEPLOY_DIR/lib/common.sh"
# shellcheck source=deploy/lib/modes.sh
. "$DEPLOY_DIR/lib/modes.sh"
# shellcheck source=deploy/lib/build.sh
. "$DEPLOY_DIR/lib/build.sh"
# shellcheck source=deploy/lib/migrate.sh
. "$DEPLOY_DIR/lib/migrate.sh"
# shellcheck source=deploy/lib/switch.sh
. "$DEPLOY_DIR/lib/switch.sh"

readonly RUNID_RE='^[0-9]{14}-[0-9a-f]{6}$'

trap '' HUP
trap 'TERM_REQUESTED=1' TERM

# cleanup — каталог запуска state/run/<runid> больше не нужен.
# shellcheck disable=SC2317  # вызывается только из trap EXIT; shellcheck 0.9 считает тело недостижимым
cleanup() {
    if [[ -n $STATE && $RUNID =~ $RUNID_RE ]]; then
        rm -rf "${STATE:?}/run/$RUNID"
    fi
    return 0
}

# housekeeping — state/run/* старше суток, status.* сверх 20 последних, qcheck.* старше 2 суток.
housekeeping() {
    local f keep=20 others=()
    find "$STATE/run" -mindepth 1 -maxdepth 1 -mmin +1440 ! -name "$RUNID" -exec rm -rf {} + || true
    find "$STATE" -maxdepth 1 -type f -name 'qcheck.*' -mmin +2880 -delete || true
    # Имена status.<YYYYmmddHHMMSS-…> упорядочены по времени; свой — не трогаем.
    for f in "$STATE"/status.*; do
        if [[ -f $f && $f != "$STATE/status.$RUNID" ]]; then
            others+=("$f")
        fi
    done
    if ((${#others[@]} > keep - 1)); then
        rm -f -- "${others[@]:0:${#others[@]}-keep+1}"
    fi
    return 0
}

main() {
    RUNID=${1-} SHA=${2-} MODE=${3-}
    load_config
    if ! [[ $RUNID =~ $RUNID_RE ]] || [[ -z $BASE || ! -d $STATE ]]; then
        log "неверный запуск: runid $(printf '%q' "$RUNID"), BASE=${BASE:-?} (конфиг $CONF)"
        exit 2
    fi
    if ! [[ $SHA =~ $SHA_RE && $MODE =~ ^(auto|rollback|abort|prepare|finish|bootstrap)$ ]]; then
        log "неверные аргументы: $(printf '%q ' "$SHA" "$MODE")"
        status_result 2 bad-args
        cleanup
        exit 2
    fi

    # Каждый manage.py (и любой python выката) — только с прод-настройками, что бы ни пришло из
    # окружения вызывающего (bootstrap наследует окружение владельца).
    export DJANGO_SETTINGS_MODULE=cargo.settings

    exec 9>"$STATE/lock"
    if ! flock -n 9; then
        log 'блокировка state/lock занята другим выкатом'
        status_result 2 busy
        cleanup
        exit 2
    fi
    trap cleanup EXIT
    housekeeping

    EXECUTOR_SHA=$(state_get "run/$RUNID/args" executor_sha)
    PREVIOUS=$(sha_of_current)
    # Мёртвый inprogress разбирает только abort; поверх него не пишем (обёртка это уже проверила).
    if [[ $MODE != abort && (-e $STATE/inprogress || -L $STATE/inprogress) ]]; then
        log 'есть state/inprogress прерванного выката — выполните abort'
        status_result 2 refused
        exit 2
    fi
    log "исполнитель: mode=$MODE sha=$SHA previous=${PREVIOUS:-нет} executor_sha=${EXECUTOR_SHA:-?}"
    # abort пишет свой inprogress сам (mode_abort): сначала читает прежний — его поля переходят
    # в aborting_*, иначе прерванный abort потерял бы исходную цель.
    if [[ $MODE != abort ]]; then
        CUR_STEP=fetch
        inprogress_write
    fi

    "mode_$MODE"
    finish_with 4 critical "режим $MODE завершился без итога"
}

main "$@"
