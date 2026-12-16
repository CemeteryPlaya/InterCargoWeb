#!/usr/bin/env bash
# deploy/lib/switch.sh — переключение, перезапуск, проверка жизни, автооткат, успех (спека
# «Исполнитель», шаги 8–10, «Провал», «Расписания после отката»). Подключается deploy/deploy.sh
# после common.sh и build.sh.
#
# Шаги статуса: switch → restart → schedules → health (провал любого — rollback) → cleanup.
# Перезапуск — только командами sudoers (cargointer, cargointer-bot — restart; qcluster — только
# restart --no-block: старый процесс доделывает задачи до 30 мин, выкат его не ждёт). Дочерние
# процессы, которые могут пережить шаг или отвязаться (sudo systemctl, systemd-run, curl,
# manage.py), запускаются с закрытым fd 9: блокировку держит только исполнитель.
# Релиз с остановкой (finish со stop): stop_services / start_services, после переключения — без
# отката, 4 critical (switch_release_stopped).
set -Eeuo pipefail

readonly HEALTH_DEFAULT_HOST=cargointer.kz
readonly HEALTH_HOST_RE='^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$'
# Вывод `manage.py shell -c`: строки «UNIMPORTABLE <func>» — расписания, чья функция не
# импортируется (прочий вывод shell, например об автоимпорте, игнорируется).
readonly SCHEDULES_CHECK_PY='import importlib
from django_q.models import Schedule
for func in Schedule.objects.values_list("func", flat=True).distinct():
    module, _, attr = (func or "").rpartition(".")
    try:
        getattr(importlib.import_module(module), attr)
    except Exception:
        print("UNIMPORTABLE " + str(func))'

HEALTH_HOST='' HEALTH_HOST_SRC='' HEALTH_REASON='' QCLUSTER_STATE=''

# atomic_link TARGET LINK — ссылка LINK → TARGET атомарно; остаток LINK.tmp после сбоя не мешает.
atomic_link() {
    rm -f -- "$2.tmp" && ln -s -- "$1" "$2.tmp" && mv -T -- "$2.tmp" "$2"
}

# mono_us_now — CLOCK_MONOTONIC в мкс: первое поле /proc/uptime × 10⁶ (файл — ключ PROC_UPTIME
# конфига, для тестов). keep in sync with deploy/cargointer-deploy: mono_us_now.
mono_us_now() {
    local f up frac
    f=$(conf_get PROC_UPTIME /proc/uptime)
    read -r up _ <"$f" || return 1
    [[ $up =~ ^[0-9]+([.][0-9]+)?$ ]] || return 1
    frac=0
    [[ $up == *.* ]] && frac=${up#*.}
    frac=${frac}000000
    printf '%s\n' "$((${up%%.*} * 1000000 + 10#${frac:0:6}))"
}

# switch_links SHA — state/qcheck.<runid> (момент переключения и NRestarts qcluster для
# отложенной проверки), затем ссылки current → releases/SHA и STATIC_LINK → <BASE>/releases/SHA/static.
# Нет каталога releases/SHA (например, его убрало хранение) — выход 1 без изменений: битой
# ссылки current быть не должно.
switch_links() {
    local sha=$1 link mono nrest
    if ! [[ $sha =~ $SHA_RE && -d $BASE/releases/$sha ]]; then
        log "переключение: нет релиза $(printf '%q' "$sha") в $BASE/releases — ссылки не меняются"
        return 1
    fi
    link=$(conf_get STATIC_LINK /var/www/cargointer/static)
    mono=$(mono_us_now) || mono=''
    nrest=$(systemctl show -p NRestarts --value cargointer-qcluster 9>&-) || nrest=''
    if ! state_write "qcheck.$RUNID" "switched_mono_us=$mono" "nrestarts=$nrest" "sha=$sha"; then
        log "state/qcheck.$RUNID не записан — отложенная проверка qcluster сообщит о нём"
    fi
    log "переключение ссылок на ${sha:0:7}: current → releases/$sha, $link → $BASE/releases/$sha/static"
    if ! atomic_link "releases/$sha" "$BASE/current"; then
        log "переключение: ссылка $BASE/current не заменена"
        return 1
    fi
    if ! atomic_link "$BASE/releases/$sha/static" "$link"; then
        log "переключение: ссылка $link не заменена"
        return 1
    fi
    return 0
}

# restart_services — перезапуск юнитов (ровно команды sudoers). 1 — не перезапустился cargointer
# или cargointer-bot; сбой qcluster (--no-block) — только журнал и строка сообщения.
restart_services() {
    local rc=0
    if ! sudo -n /usr/bin/systemctl restart cargointer 9>&-; then
        log 'перезапуск cargointer не удался'
        rc=1
    fi
    if ! sudo -n /usr/bin/systemctl restart cargointer-bot 9>&-; then
        log 'перезапуск cargointer-bot не удался'
        rc=1
    fi
    if ! sudo -n /usr/bin/systemctl restart --no-block cargointer-qcluster 9>&-; then
        log 'перезапуск cargointer-qcluster (--no-block) не удался'
        extra_line 'перезапуск cargointer-qcluster не удался — проверьте фоновые задачи'
    fi
    return "$rc"
}

# stop_services — finish со stop: остановка (ровно команды sudoers) в порядке cargointer-qcluster
# (systemctl ждёт его задач до TimeoutStopSec), cargointer, cargointer-bot. Первый сбой — выход 1
# (дальше не останавливаем; решает finish_failed_before_switch).
stop_services() {
    local u
    for u in cargointer-qcluster cargointer cargointer-bot; do
        if ! sudo -n /usr/bin/systemctl stop "$u" 9>&-; then
            log "остановка $u не удалась"
            return 1
        fi
        log "остановлен $u"
    done
    return 0
}

# start_services — запуск после остановки: отдельного start в sudoers нет, restart остановленного
# юнита его запускает (cargointer, cargointer-bot — restart; qcluster — только restart --no-block).
start_services() {
    restart_services
}

# health_host — хост проверки жизни → HEALTH_HOST, источник → HEALTH_HOST_SRC:
# DEPLOY_HEALTH_HOST, иначе хост из CANONICAL_SITE_URL (без схемы, пути, порта, «/»), иначе
# cargointer.kz (значение по умолчанию settings.CANONICAL_SITE_URL). Хост должен быть в
# ALLOWED_HOSTS прода (это проверяет SETUP.txt).
health_host() {
    local v src=DEPLOY_HEALTH_HOST
    v=$(env_get DEPLOY_HEALTH_HOST)
    if [[ -z $v ]]; then
        v=$(env_get CANONICAL_SITE_URL)
        src=CANONICAL_SITE_URL
    fi
    v=${v#*://}
    v=${v%%/*}
    v=${v##*@}
    v=${v%%:*}
    if [[ -z $v ]]; then
        v=$HEALTH_DEFAULT_HOST
        src='по умолчанию: нет DEPLOY_HEALTH_HOST и CANONICAL_SITE_URL в shared/.env'
    elif ! [[ $v =~ $HEALTH_HOST_RE ]]; then
        log "проверка жизни: неверный хост $(printf '%q' "$v") из $src — используется $HEALTH_DEFAULT_HOST"
        v=$HEALTH_DEFAULT_HOST
        src="по умолчанию: неверное значение $src"
    fi
    HEALTH_HOST=$v
    HEALTH_HOST_SRC=$src
}

# health_once SHA ADDR — одна попытка: /healthz/ → 200 и revision == SHA, затем статика
# /static/admin/css/base.css → 200 (через Nginx: тот же хост и --resolve). Причина провала —
# HEALTH_REASON.
health_once() {
    local want=$1 addr=$2 out code body got scode
    out=$(curl -sS --max-time 5 --resolve "$HEALTH_HOST:443:$addr" -w '\n%{http_code}' \
        "https://$HEALTH_HOST/healthz/" 9>&-) || true
    code=${out##*$'\n'}
    body=${out%$'\n'*}
    if [[ $code != 200 ]]; then
        HEALTH_REASON="healthz: код ${code:-нет}"
        return 1
    fi
    got=''
    if [[ $body =~ \"revision\"[[:space:]]*:[[:space:]]*\"([^\"]*)\" ]]; then
        got=${BASH_REMATCH[1]}
    fi
    if [[ $got != "$want" ]]; then
        HEALTH_REASON="healthz: revision ${got:-?} вместо $want"
        return 1
    fi
    scode=$(curl -sS --max-time 5 --resolve "$HEALTH_HOST:443:$addr" -o /dev/null -w '%{http_code}' \
        "https://$HEALTH_HOST/static/admin/css/base.css" 9>&-) || true
    if [[ $scode != 200 ]]; then
        HEALTH_REASON="статика /static/admin/css/base.css: код ${scode:-нет}"
        return 1
    fi
    return 0
}

# health_check SHA — шаг 9: до HEALTH_TIMEOUT с (попытка каждые 2 с) health_once; затем через
# HEALTH_SETTLE с cargointer и cargointer-bot всё ещё active. 0 — пройдена, 1 — нет (HEALTH_REASON).
# Состояние qcluster (на успех не влияет) — в QCLUSTER_STATE.
health_check() {
    local want=$1 addr timeout settle deadline tries=0 out
    health_host
    addr=$(env_get DEPLOY_HEALTH_ADDR)
    addr=${addr:-127.0.0.1}
    timeout=$(conf_num HEALTH_TIMEOUT 40)
    timeout=${timeout%%.*}
    settle=$(conf_num HEALTH_SETTLE 5)
    HEALTH_REASON=''
    log "проверка жизни ${want:0:7}: хост $HEALTH_HOST ($HEALTH_HOST_SRC; должен быть в ALLOWED_HOSTS), адрес $addr, до $timeout с"
    deadline=$((SECONDS + timeout))
    while :; do
        tries=$((tries + 1))
        if health_once "$want" "$addr"; then
            break
        fi
        log "проверка жизни ${want:0:7}: попытка $tries — $HEALTH_REASON"
        if ((SECONDS >= deadline)); then
            log "проверка жизни ${want:0:7}: не пройдена ($HEALTH_REASON)"
            return 1
        fi
        check_term
        sleep 2
    done
    sleep "$settle"
    out=$(systemctl is-active cargointer cargointer-bot 9>&-) || true
    if [[ $out != $'active\nactive' ]]; then
        HEALTH_REASON="через $settle с cargointer/cargointer-bot не active (${out//$'\n'/, })"
        log "проверка жизни ${want:0:7}: не пройдена ($HEALTH_REASON)"
        return 1
    fi
    QCLUSTER_STATE=$(systemctl is-active cargointer-qcluster 9>&-) || true
    QCLUSTER_STATE=${QCLUSTER_STATE:-unknown}
    log "проверка жизни ${want:0:7}: пройдена (cargointer-qcluster: $QCLUSTER_STATE)"
    return 0
}

# qcluster_line — строка сообщения о состоянии qcluster после проверки жизни.
qcluster_line() {
    local delay
    delay=$(conf_get QCHECK_DELAY 55m)
    case $QCLUSTER_STATE in
        active) extra_line "cargointer-qcluster: active (окончательно — проверка через $delay)" ;;
        deactivating) extra_line "cargointer-qcluster: deactivating — старый процесс доделывает задачи (окончательно — проверка через $delay)" ;;
        *) extra_line "cargointer-qcluster: ${QCLUSTER_STATE:-?} — проверьте фоновые задачи" ;;
    esac
}

# auto_rollback PREV REASON — спека «Провал» после переключения (не релиз с остановкой): ссылки на
# PREV, перезапуск как в шаге 8, проверка жизни с revision == PREV. Успех — 3 rolled-back,
# провал — 4 critical; без повторов, сервисы как есть. Схема не откатывается.
auto_rollback() {
    local prev=$1 reason=$2 failed=$CUR_STEP
    if [[ -n $CUR_STEP && $STEP_REPORTED != "$CUR_STEP" ]]; then
        status_step "$CUR_STEP" fail
    fi
    log "провал после переключения (шаг $failed: $reason) — откат на ${prev:0:7}"
    inprogress_step rollback
    if ! switch_links "$prev"; then
        finish_with 4 critical "КРИТИЧНО: откат не помог — ссылки не возвращены на ${prev:0:7} (выкат ${SHA:0:7}, шаг $failed: $reason); восстановление — SETUP.txt, «Ручное восстановление»"
    fi
    # Таймер проверки qcluster ставит только успех: файл отката не нужен.
    rm -f "$STATE/qcheck.$RUNID"
    if ! restart_services; then
        log 'откат: перезапуск выполнен не полностью — решит проверка жизни'
    fi
    if health_check "$prev"; then
        status_step rollback ok
        qcluster_line
        finish_with 3 rolled-back "откатился на ${prev:0:7}: выкат ${SHA:0:7} не прошёл (шаг $failed: $reason)"
    fi
    finish_with 4 critical "КРИТИЧНО: откат не помог — проверка жизни ${prev:0:7} не пройдена ($HEALTH_REASON); выкат ${SHA:0:7}, шаг $failed: $reason; сервисы оставлены как есть — SETUP.txt, «Ручное восстановление»"
}

# switch_release REL PREV SHA — шаги 8–9: switch → restart → schedules (setup_background_schedules
# нового релиза) → health. Провал любого шага — auto_rollback PREV (выход). Успех — возврат 0.
switch_release() {
    local rel=$1 prev=$2 sha=$3
    inprogress_step switch
    if ! switch_links "$sha"; then
        auto_rollback "$prev" 'переключение ссылок не удалось'
    fi
    inprogress_step restart
    if ! restart_services; then
        auto_rollback "$prev" 'перезапуск cargointer/cargointer-bot не удался'
    fi
    inprogress_step schedules
    if ! manage "$rel" setup_background_schedules; then
        auto_rollback "$prev" 'setup_background_schedules не прошёл'
    fi
    inprogress_step health
    if ! health_check "$sha"; then
        auto_rollback "$prev" "проверка жизни не пройдена: $HEALTH_REASON"
    fi
    status_step health ok
    return 0
}

# fail_after_switch_stopped REASON — спека «Провал» после переключения в релизе с остановкой:
# без отката (старый код несовместим с уже изменённой схемой), 4 critical; сервисы как есть.
fail_after_switch_stopped() {
    local reason=$1 failed=$CUR_STEP
    if [[ -n $CUR_STEP && $STEP_REPORTED != "$CUR_STEP" ]]; then
        status_step "$CUR_STEP" fail
    fi
    rm -f "$STATE/qcheck.$RUNID"
    finish_with 4 critical "КРИТИЧНО: релиз с остановкой ${SHA:0:7} не прошёл после migrate (шаг $failed: $reason); без отката — старый код несовместим со схемой; восстановление из дампа (backups/) — SETUP.txt, «Ручное восстановление»"
}

# switch_release_stopped REL SHA — finish со stop после migrate (сервисы остановлены, стоит
# state/maintenance): switch → удаление maintenance → restart (запуск) → schedules → health.
# Провал любого шага — fail_after_switch_stopped (без отката). Успех — возврат 0.
switch_release_stopped() {
    local rel=$1 sha=$2
    inprogress_step switch
    if ! switch_links "$sha"; then
        fail_after_switch_stopped 'переключение ссылок не удалось; сервисы остановлены, state/maintenance оставлен'
    fi
    if ! rm -f -- "$STATE/maintenance"; then
        fail_after_switch_stopped 'state/maintenance не удалён — юниты не запустятся; сервисы остановлены'
    fi
    log 'state/maintenance удалён'
    inprogress_step restart
    if ! start_services; then
        fail_after_switch_stopped 'запуск cargointer/cargointer-bot не удался'
    fi
    inprogress_step schedules
    if ! manage "$rel" setup_background_schedules; then
        fail_after_switch_stopped 'setup_background_schedules не прошёл'
    fi
    inprogress_step health
    if ! health_check "$sha"; then
        fail_after_switch_stopped "проверка жизни не пройдена: $HEALTH_REASON"
    fi
    status_step health ok
    return 0
}

# check_schedules_importable REL — после rollback: функции расписаний django-q, которые не
# импортируются в целевом релизе REL (новом current), — в сообщение. Расписания не удаляются.
check_schedules_importable() {
    local rel=$1 out line bad=''
    if ! out=$(manage "$rel" shell -c "$SCHEDULES_CHECK_PY"); then
        log 'проверка расписаний: manage.py shell не выполнился'
        extra_line 'проверка расписаний django-q не выполнилась — проверьте Schedule вручную'
        return 0
    fi
    while IFS= read -r line; do
        line=${line%$'\r'}
        if [[ $line == 'UNIMPORTABLE '* ]]; then
            bad+="${bad:+, }${line#UNIMPORTABLE }"
        fi
    done <<<"$out"
    if [[ -n $bad ]]; then
        log "проверка расписаний: не импортируются: $bad"
        extra_line "расписания на отсутствующие функции: $bad; не удалены"
    else
        log 'проверка расписаний: все функции импортируются'
    fi
    return 0
}

# on_success SHA [WORD] — шаг 10: SHA в state/deployed (finished — ещё finish_record: барьер,
# удаление prepared, напоминание), хранение релизов/venv, отложенная проверка qcluster
# (systemd-run --user таймер → обёртка --qcluster-check <runid>), итог 0 WORD
# (deployed | rolled-back-to-target | finished).
on_success() {
    local sha=$1 word=${2:-deployed} delay title
    inprogress_step cleanup
    if [[ $(state_get deferred sha) == "$sha" ]]; then
        extra_line 'отложенный выкат дождался окончания прихода'
    fi
    if ! deployed_add "$sha"; then
        log "SHA $sha не записан в state/deployed"
        extra_line 'SHA не записан в state/deployed — rollback на него будет отклонён'
    fi
    if [[ $word == finished ]]; then
        finish_record "$sha"
    fi
    cleanup_old_releases
    delay=$(conf_get QCHECK_DELAY 55m)
    if ! XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)} systemd-run --user --collect \
        "--on-active=$delay" "--unit=cargointer-qcheck-$RUNID" "--setenv=CARGOINTER_DEPLOY_CONF=$CONF" \
        /bin/bash "$WRAPPER" --qcluster-check "$RUNID" 9>&-; then
        log 'systemd-run: отложенная проверка qcluster не поставлена'
        extra_line 'отложенная проверка qcluster не поставлена — проверьте фоновые задачи вручную'
    fi
    qcluster_line
    case $word in
        rolled-back-to-target) title="откат на ${sha:0:7} выполнен" ;;
        finished) title="ручной релиз ${sha:0:7} выкачен (finish)" ;;
        *) title="выкачен ${sha:0:7}" ;;
    esac
    finish_with 0 "$word" "$title"
}
