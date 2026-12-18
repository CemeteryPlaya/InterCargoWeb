#!/usr/bin/env bash
# deploy/lib/modes.sh — режимы исполнителя и проверки до сборки (спека «Исполнитель», шаги 0–5).
# Подключается deploy/deploy.sh после common.sh; сборка, миграции и переключение — build.sh,
# migrate.sh, switch.sh.
#
# bootstrap — только сборка (build_release) и запись в state/deployed.
# Порядок: abort/finish — до шагов 1–3 (их SHA — не «цель выката»); шаг 0 — пока есть
# state/prepared, auto задержан (5), второй prepare — отказ (2); шаг 1 (preflight) — есть
# current и он чист; шаг 2 — sha == current; шаг 3 (direction) — вперёд/назад; шаг 4 (hold) —
# задержка ручных релизов (только вперёд и только auto).
set -Eeuo pipefail

DIRECTION=''

readonly BARRIER_TEXT='откат через релиз с остановкой невозможен (схема или пакеты несовместимы), восстановление из дампа вручную'
readonly BOOTSTRAP_REFUSED_TEXT='bootstrap только для перехода: current уже есть — используйте auto/rollback'
readonly HOLD_HOWTO='Run workflow mode=prepare → ваши шаги → mode=finish (или mode=abort)'

# dirty_tree DIR — строки `git status --porcelain` рабочего дерева, мешающие выкату: любые
# изменения отслеживаемых файлов и неотслеживаемые файлы в */migrations/ (прочие «??» — нет).
# Сбой git status — выход 1.
dirty_tree() {
    local out line
    out=$(git --no-optional-locks -C "$1" -c core.quotePath=false status --porcelain --untracked-files=all) ||
        return 1
    while IFS= read -r line; do
        [[ -n $line ]] || continue
        if [[ $line == '?? '* && ${line#'?? '} != */migrations/* ]]; then
            continue
        fi
        printf '%s\n' "$line"
    done <<<"$out"
    return 0
}

# preflight — шаги 1–2: current есть и чист (rollback/abort — только предупреждение), sha ≠ current.
preflight() {
    local dirty
    inprogress_step preflight
    if [[ -z $PREVIOUS || ! -d $BASE/current ]]; then
        finish_with 2 refused 'отказ: нет current: выполните переход'
    fi
    if ! dirty=$(dirty_tree "$BASE/current"); then
        dirty='(git status в current не выполнился)'
    fi
    if [[ -n $dirty ]]; then
        log "current не чист:"$'\n'"$dirty"
        case $MODE in
            rollback | abort)
                extra_line "предупреждение: в current изменены файлы (откат их не трогает):"$'\n'"$dirty"
                ;;
            *)
                extra_line "$dirty"
                finish_with 2 refused 'отказ: в current изменены файлы — перенесите изменения в git или откатите их'
                ;;
        esac
    fi
    if [[ $SHA == "$PREVIOUS" ]]; then
        if [[ $MODE == auto ]]; then
            finish_with 0 noop "${SHA:0:7} уже выкачен — нечего делать"
        fi
        finish_with 2 refused "отказ: ${SHA:0:7} уже текущий релиз (режим $MODE)"
    fi
}

# barrier_after SHA — первый барьер (state/barriers), для которого SHA — строгий предок.
barrier_after() {
    local b
    [[ -f $STATE/barriers ]] || return 1
    while IFS= read -r b; do
        if [[ $b =~ $SHA_RE && $b != "$1" ]] && is_ancestor "$1" "$b"; then
            printf '%s\n' "$b"
            return 0
        fi
    done <"$STATE/barriers"
    return 1
}

# direction — шаг 3: вперёд (потомок previous и first-parent main) — только auto/prepare;
# назад (предок previous) — только rollback, на выкатывавшийся SHA, не через барьер и не через
# destructive-ok; иначе отказ.
direction() {
    local b
    inprogress_step direction
    if is_ancestor "$PREVIOUS" "$SHA"; then
        DIRECTION=forward
        case $MODE in
            auto | prepare) ;;
            *) finish_with 2 refused "отказ: rollback только назад — ${SHA:0:7} новее текущего ${PREVIOUS:0:7}" ;;
        esac
        if ! in_first_parent "$SHA"; then
            finish_with 2 refused "отказ: промежуточный коммит PR — не цель выката (${SHA:0:7} не в first-parent истории main)"
        fi
    elif is_ancestor "$SHA" "$PREVIOUS"; then
        DIRECTION=backward
        if [[ $MODE != rollback ]]; then
            finish_with 2 refused "отказ: не новее текущего (${SHA:0:7} — предок ${PREVIOUS:0:7}); назад — только mode=rollback"
        fi
        if ! in_deployed "$SHA"; then
            finish_with 2 refused "отказ: этот коммит не выкатывался успешно (${SHA:0:7} нет в state/deployed)"
        fi
        if b=$(barrier_after "$SHA"); then
            finish_with 2 refused "отказ: $BARRIER_TEXT (барьер ${b:0:7})"
        fi
        if range_has_destructive_ok "$SHA" "$PREVIOUS"; then
            finish_with 2 refused "отказ: $BARRIER_TEXT (в ${SHA:0:7}..${PREVIOUS:0:7} есть destructive-ok)"
        fi
    else
        finish_with 2 refused "отказ: ${SHA:0:7} ни потомок, ни предок текущего ${PREVIOUS:0:7} (история переписана)"
    fi
}

# hold — шаг 4 (только вперёд и только auto): файлы deploy/manual/ или миграции с отметкой
# destructive-ok в previous..sha → 5 held; в Telegram — содержимое файлов и инструкция.
# Решение — по фактически выкаченному previous: следующий пуш задержанный релиз не проскочит.
hold() {
    local files destr f body unknown=0
    inprogress_step hold
    if [[ $DIRECTION != forward || $MODE != auto ]]; then
        return 0
    fi
    # Сбой git — задержка (осторожная сторона).
    if ! files=$(manual_files "$PREVIOUS" "$SHA"); then
        files='' unknown=1
        extra_line 'не удалось получить список deploy/manual/ — задержка на всякий случай'
    fi
    if ! destr=$(destructive_ok_migrations "$PREVIOUS" "$SHA"); then
        destr='? (не удалось разобрать миграции диапазона)'
    fi
    if [[ -z $files && -z $destr && $unknown == 0 ]]; then
        return 0
    fi
    while IFS= read -r f; do
        [[ -n $f ]] || continue
        body=$(git_repo show "$SHA:$f" 2>/dev/null) || body='(не прочитан)'
        extra_line "── $f ──"$'\n'"$body"
    done <<<"$files"
    if [[ -n $destr ]]; then
        extra_line "миграции с отметкой destructive-ok:"$'\n'"$destr"
    fi
    extra_line "$HOLD_HOWTO"
    finish_with 5 held "задержан: ручной релиз ${SHA:0:7} (относительно выкаченного ${PREVIOUS:0:7})"
}

# --------------------------------------------------------------------------------------
# Сессия прихода: отложенный выкат (спека autofix 5.7; состояние — common.sh, deferred_settle)
# --------------------------------------------------------------------------------------

# state/deferred (sha=, first_at= — эпоха, attempts=) — SHA, чей auto отложен; повтор —
# пользовательский таймер systemd cargointer-deferred-<sha7>-<runid> (имя — новое на каждую
# постановку: тик ставит таймер изнутри своего же юнита .service) каждые DEFERRED_EVERY; сдача
# через DEFERRED_GIVE_UP_SECONDS (5 ч 30 мин); state/deferred.last (last=<sha> <эпоха> own|other)
# — снятая отсрочка: отставший тик этого SHA в течение DEFERRED_LAST_WINDOW_SECONDS после снятия
# чужим запуском (other) — тихий superseded.
readonly DEFERRED_EVERY=10m
readonly DEFERRED_EVERY_TEXT='10 мин'
readonly DEFERRED_GIVE_UP_SECONDS=19800
readonly DEFERRED_LAST_WINDOW_SECONDS=1800
# Предел deploy_guard: зависшая БД не держит блокировку выката (по истечении — «сбой» = свободно).
readonly DEPLOY_GUARD_TIMEOUT=60
ARRIVAL_ID=''

# deferred_superseded — сразу после шага 0 auto: (б′) отставший тик, затем (б) вытеснение.
# (б′): есть отсрочка D и SHA — строгий предок D (тик ждал блокировку, пока откладывали более
# новый D), или отсрочки нет, а state/deferred.last — отсрочка этого SHA, снятая чужим запуском
# (other: выкат более нового, rollback…) не позже DEFERRED_LAST_WINDOW_SECONDS назад, при любом
# родстве с current (тик ждал блокировку, пока шёл тот запуск) → тихий 0 superseded; отсрочку D
# не трогает (deferred_settle: SHA ≠ D, current не менялся). Снятая своим итогом (own) — не
# мешает: повторный явный запуск того же SHA (после сдачи, abort…) идёт обычным путём.
# (б): SHA == D, а голова origin/main (после fetch обёртки) другая → 0 superseded, отсрочка
# снимается в finish_with.
# shellcheck disable=SC2034  # MSG_QUIET, MSG_ICON — глобальные common.sh: их читает finish_with
deferred_superseded() {
    local d last lsha='' lat='' lkind='' now tip
    d=$(state_get deferred sha)
    if [[ $d =~ $SHA_RE ]]; then
        if [[ $SHA != "$d" ]] && is_ancestor "$SHA" "$d"; then
            MSG_QUIET=1
            finish_with 0 superseded "отставший тик ${SHA:0:7}: отложен более новый ${d:0:7} — ничего не делаю"
        fi
    else
        last=$(state_get deferred.last last)
        read -r lsha lat lkind _ <<<"$last" || true
        now=$(date +%s)
        if [[ $lsha == "$SHA" && $lat =~ ^[0-9]+$ && $lkind != own ]] &&
            ((now - lat <= DEFERRED_LAST_WINDOW_SECONDS)); then
            MSG_QUIET=1
            finish_with 0 superseded "отставший тик ${SHA:0:7}: его отсрочку снял другой запуск (current ${PREVIOUS:0:7}) — ничего не делаю"
        fi
    fi
    if [[ $SHA == "$d" ]]; then
        if ! tip=$(git_repo rev-parse -q --verify 'refs/remotes/origin/main^{commit}'); then
            log 'вытеснение: голова origin/main не прочитана — проверка пропущена'
            return 0
        fi
        if [[ $tip != "$SHA" ]]; then
            MSG_ICON='⏭'
            finish_with 0 superseded "выкат ${SHA:0:7} вытеснен ${tip:0:7}: более новый коммит выкатит свой запуск"
        fi
    fi
    return 0
}

# arrival_guard REL — `manage.py deploy_guard` релиза REL (как manage, но под timeout
# DEPLOY_GUARD_TIMEOUT; stderr команды — в журнал выката): 0 — свободно, 1 — занято (ARRIVAL_ID).
# Нет команды в релизе (старый релиз) — свободно. Выход 3 — занято; любой иной код (4 —
# «guard_error <класс>» сбоя внутри команды, 124 — таймаут, прочее) — свободно: журнал и строка
# в сообщении.
arrival_guard() {
    local rel=$1 out='' rc=0 reason re='^arrival_session_active id=([0-9]+)$'
    local err_re='^guard_error ([A-Za-z_][A-Za-z0-9_.]*)$'
    ARRIVAL_ID=''
    if [[ ! -f $rel/ops/management/commands/deploy_guard.py ]]; then
        log "deploy_guard: в релизе ${rel##*/} нет команды — считаем свободно"
        return 0
    fi
    out=$(cd "$rel" && timeout "$DEPLOY_GUARD_TIMEOUT" env DJANGO_SETTINGS_MODULE=cargo.settings \
        "$rel/.venv/bin/python" "$rel/manage.py" deploy_guard 9>&-) || rc=$?
    out=${out%%$'\n'*}
    out=${out%$'\r'}
    case $rc in
        0)
            log "deploy_guard (${rel##*/}): сессии прихода нет"
            return 0
            ;;
        3)
            ARRIVAL_ID='?'
            if [[ $out =~ $re ]]; then
                ARRIVAL_ID=${BASH_REMATCH[1]}
            fi
            log "deploy_guard (${rel##*/}): идёт приход, сессия id=$ARRIVAL_ID"
            return 1
            ;;
        *)
            reason="код $rc"
            if ((rc == 124)); then
                reason="таймаут $DEPLOY_GUARD_TIMEOUT с"
            elif [[ $out =~ $err_re ]]; then
                reason="guard_error ${BASH_REMATCH[1]}"
            fi
            log "deploy_guard (${rel##*/}): $reason — проверка не выполнена, считаем свободно"
            extra_line "проверка сессии прихода не выполнилась ($reason) — выкат продолжен"
            return 0
            ;;
    esac
}

# deferred_timer_set — (в) таймер повтора на SHA: снять прежние cargointer-deferred-*, затем
# повторяющийся транзиентный таймер (через 10 мин и далее каждые 10 мин) → обёртка
# локально «<sha> auto». Имя юнита — cargointer-deferred-<sha7>-<runid>: тик, ставящий таймер на
# свой же SHA, работает внутри юнита .service прежнего имени, и systemd-run с тем же именем
# отказал бы. Сбой — журнал и строка в сообщении.
deferred_timer_set() {
    local xdg=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
    deferred_timer_stop
    if ! XDG_RUNTIME_DIR=$xdg systemctl --user reset-failed 'cargointer-deferred-*' 9>&-; then
        log 'systemctl --user reset-failed cargointer-deferred-* не удался'
    fi
    if ! XDG_RUNTIME_DIR=$xdg systemd-run --user --collect "--on-active=$DEFERRED_EVERY" \
        "--on-unit-active=$DEFERRED_EVERY" "--unit=cargointer-deferred-${SHA:0:7}-$RUNID" \
        "--setenv=CARGOINTER_DEPLOY_CONF=$CONF" /bin/bash "$WRAPPER" "$SHA" auto 9>&-; then
        log 'systemd-run: таймер повтора отложенного выката не поставлен'
        extra_line 'таймер повтора не поставлен — Run workflow mode=auto позже'
    fi
    return 0
}

# arrival_busy — «занято» на проверке №1/№2 (выход через finish_with; релиз, если собран,
# остаётся). SHA уже отложен (== D): (г) срок DEFERRED_GIVE_UP_SECONDS от first_at вышел →
# 3 deferred-expired; иначе attempts+1, таймер не трогается, тихий 2 arrival-busy. Первый раз
# для SHA (в state/deferred другой SHA или ничего) — (в) новая отсрочка и таймер на SHA,
# сообщение ⏸ с крайним временем.
# shellcheck disable=SC2034  # MSG_QUIET, MSG_ICON — глобальные common.sh: их читает finish_with
arrival_busy() {
    local d first attempts now deadline
    d=$(state_get deferred sha)
    now=$(date +%s)
    if [[ $d == "$SHA" ]]; then
        first=$(state_get deferred first_at)
        [[ $first =~ ^[0-9]+$ ]] || first=$now
        attempts=$(state_get deferred attempts)
        [[ $attempts =~ ^[0-9]+$ ]] || attempts=1
        if ((now - first >= DEFERRED_GIVE_UP_SECONDS)); then
            MSG_ICON='⚠️'
            finish_with 3 deferred-expired "отложенный выкат ${SHA:0:7} не дождался окончания прихода (сессия id=$ARRIVAL_ID, попыток $attempts) — не выкачено, сайт не тронут; Run workflow auto позже"
        fi
        attempts=$((attempts + 1))
        state_write deferred "sha=$SHA" "first_at=$first" "attempts=$attempts" ||
            log 'state/deferred не обновлён'
        MSG_QUIET=1
        finish_with 2 arrival-busy "выкат ${SHA:0:7} снова отложен: идёт приход (сессия id=$ARRIVAL_ID), попытка $attempts"
    fi
    if ! state_write deferred "sha=$SHA" "first_at=$now" "attempts=1"; then
        log 'state/deferred не записан'
        extra_line 'state/deferred не записан — повтор может не сработать; Run workflow mode=auto позже'
    fi
    deferred_timer_set
    deadline=$(deferred_deadline "$((now + DEFERRED_GIVE_UP_SECONDS))")
    MSG_ICON='⏸'
    finish_with 2 arrival-busy "выкат ${SHA:0:7} отложен: идёт приход (сессия id=$ARRIVAL_ID); повтор каждые $DEFERRED_EVERY_TEXT до $deadline; ускорить — поставить сессию на паузу"
}

# deferred_deadline EPOCH — «HH:MM (Алматы)» (время владельца; сервер — в UTC); нет зоны
# Asia/Almaty в системе — «HH:MM UTC».
deferred_deadline() {
    local t
    if [[ -e ${TZDIR:-/usr/share/zoneinfo}/Asia/Almaty ]] && t=$(TZ=Asia/Almaty date -d "@$1" +%H:%M); then
        printf '%s (Алматы)\n' "$t"
    elif t=$(TZ=UTC date -d "@$1" +%H:%M); then
        printf '%s UTC\n' "$t"
    else
        printf '?\n'
    fi
}

# arrival_check REL — проверка сессии прихода в auto; занято → arrival_busy (выход).
arrival_check() {
    if ! arrival_guard "$1"; then
        arrival_busy
    fi
    return 0
}

# --------------------------------------------------------------------------------------
# Режимы
# --------------------------------------------------------------------------------------

# prepared_exists — есть state/prepared (идёт ручной релиз: prepare сделан, finish/abort — нет).
prepared_exists() {
    [[ -e $STATE/prepared || -L $STATE/prepared ]]
}

# auto (шаг 5): [шаг 0: есть prepared — 5 held] → [отставший тик / вытеснен — 0 superseded] →
# проверки → [№1: идёт приход по текущему релизу — 2 arrival-busy] → сборка → миграции →
# [№2: идёт приход по новому релизу — 2 arrival-busy, релиз сохраняется] → переключение
# (провал — автооткат) → успех.
mode_auto() {
    local p
    # Шаг 0: пока идёт ручной релиз, auto ничего не делает — даже при sha == current (не noop).
    if prepared_exists; then
        p=$(state_get prepared sha)
        finish_with 5 held "задержан: идёт ручной релиз ${p:0:7}"
    fi
    deferred_superseded
    preflight
    direction
    hold
    # Проверка №1 — здесь, а не в hold (у неё ранние return 0); незавершённый шаг — hold.
    arrival_check "$BASE/releases/$PREVIOUS"
    build_release "$SHA"
    migrate_release "$BASE/releases/$SHA" "$PREVIOUS" "$SHA"
    # Проверка №2: расширяющие миграции уже применены, работает старый код — допустимо.
    arrival_check "$BASE/releases/$SHA"
    switch_release "$BASE/releases/$SHA" "$PREVIOUS" "$SHA"
    on_success "$SHA" deployed
}

# rollback (шаг 5): проверки → [есть state/prepared: неявный abort подготовленного] → сборка
# (существующий чистый релиз переиспользуется) → без миграций → переключение → импорт функций
# расписаний в целевом релизе → успех 0 rolled-back-to-target.
mode_rollback() {
    preflight
    direction
    if prepared_exists; then
        rollback_implicit_abort
    fi
    build_release "$SHA"
    switch_release "$BASE/releases/$SHA" "$PREVIOUS" "$SHA"
    check_schedules_importable "$BASE/releases/$SHA"
    on_success "$SHA" rolled-back-to-target
}

# bootstrap — переход (спека «Переход на автовыкат», шаги 4–5): только сборка релиза, затем SHA
# в state/deployed; без миграций, переключения и перезапуска. Только пока current нет (шаг
# preflight): после перехода bootstrap засорил бы state/deployed (rollback, хранение).
mode_bootstrap() {
    inprogress_step preflight
    if [[ -n $PREVIOUS || -e $BASE/current || -L $BASE/current ]]; then
        finish_with 2 refused "отказ: $BOOTSTRAP_REFUSED_TEXT"
    fi
    build_release "$SHA"
    if ! deployed_add "$SHA"; then
        finish_with 3 not-deployed "релиз ${SHA:0:7} собран, но SHA не записан в state/deployed"
    fi
    finish_with 0 deployed "релиз ${SHA:0:7} собран (bootstrap): $BASE/releases/$SHA; current не менялся"
}

# --------------------------------------------------------------------------------------
# abort (спека «Исполнитель», шаги 0 и 5; «Провал»; «Сигналы»)
# --------------------------------------------------------------------------------------

readonly ABORT_MANUAL='восстановление — SETUP.txt, «Ручное восстановление»'

# abort_untouched CODE WORD TEXT — итог abort, который ничего не начинал: прежние
# state/inprogress и state/prepared остаются как есть (своего inprogress ещё нет); TERM уже не
# важен — прерывать нечего.
# shellcheck disable=SC2034  # глобальные common.sh: их читают check_term и finish_with
abort_untouched() {
    trap '' TERM
    TERM_REQUESTED=0
    INPROGRESS_KEEP=1
    CUR_STEP=abort
    finish_with "$@"
}

# abort_remove_release SHA — удалить релиз прерванного выката; current не удаляется никогда.
abort_remove_release() {
    if [[ $1 == "$(sha_of_current)" ]]; then
        log "abort: релиз $1 — current, не удаляется"
        return 0
    fi
    log "abort: удаляется релиз $1"
    remove_release "$1" || true
}

# abort_switch_to TARGET WHAT — шаги switch → restart → health на релиз TARGET (ссылки, перезапуск
# как в шаге 8, проверка жизни с revision == TARGET). Провал — 4 critical, дальше ничего (без
# повторов, сервисы как есть). WHAT — что разбирается (для сообщения).
abort_switch_to() {
    local target=$1 what=$2
    inprogress_step switch
    if ! switch_links "$target"; then
        finish_with 4 critical "КРИТИЧНО: abort не вернул ссылки на ${target:0:7} ($what); сервисы оставлены как есть — $ABORT_MANUAL"
    fi
    # Таймер проверки qcluster ставит только успешный выкат: файл abort не нужен.
    rm -f "$STATE/qcheck.$RUNID"
    inprogress_step restart
    if ! restart_services; then
        log 'abort: перезапуск выполнен не полностью — решит проверка жизни'
    fi
    inprogress_step health
    if ! health_check "$target"; then
        finish_with 4 critical "КРИТИЧНО: abort не помог — проверка жизни ${target:0:7} не пройдена ($HEALTH_REASON; $what); сервисы оставлены как есть — $ABORT_MANUAL"
    fi
    status_step health ok
    qcluster_line
}

# abort_deploy SHA PREV STEP — прерванный auto/bootstrap. Решение — по STEP (не по readlink
# current: убийство внутри автоотката после возврата ссылки, но до перезапуска оставило бы
# процессы на новом релизе): шаг switch и позже — всегда возврат на PREV с перезапуском и
# проверкой жизни, затем (только после успеха) удаление релиза SHA; раньше — прод не тронут,
# удаляется только собранный релиз SHA, без перезапуска.
abort_deploy() {
    local sha=$1 prev=$2 step=$3 what
    what="прерванный выкат ${sha:0:7}, шаг $step"
    if step_at_or_after_switch "$step"; then
        log "abort: шаг $step — переключение могло произойти: возврат на ${prev:0:7} с перезапуском и проверкой жизни"
        abort_switch_to "$prev" "$what"
        inprogress_step cleanup
        abort_remove_release "$sha"
        finish_with 0 aborted "abort: возврат на ${prev:0:7} ($what)"
    fi
    log "abort: шаг $step — до переключения: прод не тронут, удаляется собранный релиз"
    inprogress_step cleanup
    abort_remove_release "$sha"
    finish_with 0 aborted "abort: выкат ${sha:0:7} отменён до переключения ($what)"
}

# abort_rollback TARGET STEP — прерванный rollback доводится до своей цели (возврат к новому,
# вероятно сломанному релизу был бы хуже): сборка (если TARGET ещё не current; существующий
# чистый релиз переиспользуется, недостроенный — достраивается) → switch → restart → health →
# проверка импорта функций расписаний в целевом релизе (спека «Расписания после отката»; только
# сообщение, на итог не влияет). Исключение — rollback, убитый до конца своих проверок (шаги
# fetch, preflight, direction): он ещё ничего не менял, а его отказы (не из state/deployed, барьер,
# destructive-ok) не проверены — доводить его нельзя, abort его только отменяет.
abort_rollback() {
    local target=$1 step=$2 what
    what="прерванный откат на ${target:0:7}, шаг $step"
    case $step in
        fetch | preflight | direction)
            log "abort: rollback прерван до конца своих проверок (шаг $step) — не доводится"
            SHA=${PREVIOUS:-$SHA}
            inprogress_step cleanup
            finish_with 0 aborted "abort: $what — откат не доводится (его проверки направления не завершены), current не менялся; при необходимости повторите mode=rollback"
            ;;
    esac
    log "abort: прерванный rollback доводится до цели ${target:0:7}"
    if [[ $target != "$(sha_of_current)" ]]; then
        build_release "$target"
    fi
    abort_switch_to "$target" "$what"
    check_schedules_importable "$BASE/releases/$target"
    finish_with 0 aborted "abort: откат на ${target:0:7} доведён ($what)"
}

# --------------------------------------------------------------------------------------
# abort подготовленного релиза и окно остановки (Задача 19; спека «Исполнитель», шаги 0 и 5,
# «Провал», «Сигналы»)
# --------------------------------------------------------------------------------------

# ABORT_FORCE_STOP_WINDOW=1 — повторяется abort, убитый на запуске старого кода в окне остановки
# подготовленного релиза (свой шаг restart/health): state/maintenance он уже удалил, но сервисы
# могли не подняться — abort_prepared снова проходит abort_stop_window.
ABORT_FORCE_STOP_WINDOW=0

# abort_critical TEXT — 4 critical, когда ничего не менялось, а продолжать нельзя (схема частично
# изменена; релиз с остановкой после переключения). По решению плана 6 свой inprogress удаляется
# (иначе обёртка отказывала бы finish, который предлагает сообщение); state/prepared и
# state/maintenance остаются для ручного восстановления, повторный abort решит так же.
abort_critical() {
    finish_with 4 critical "$1"
}

# abort_stop_window PSHA PREV WHAT — окно остановки finish со stop (state/maintenance после провала
# или прерванный finish до переключения): правила «Провал» (план `migrate --plan` релиза PSHA
# против state/prepared.plan — stop_plan_state). Ничего не применено → state/maintenance
# удаляется ДО запуска (ExecStartPre), сервисы запускаются на старом коде PREV (current), проверка
# жизни PREV → возврат 0. Применена часть или неизвестно — 4 critical, ничего не меняется
# (abort_critical). Шаги статуса — restart, health.
abort_stop_window() {
    local psha=$1 prev=$2 what=$3 msha rc=0
    msha=$(state_get maintenance sha)
    if ! [[ $psha =~ $SHA_RE ]] || [[ -n $msha && $msha != "$psha" ]]; then
        abort_critical "КРИТИЧНО: окно остановки не разобрано (релиз $(printf '%q' "${psha:0:7}"), state/maintenance $(printf '%q' "${msha:0:7}")) — неизвестно, что применено ($what); ничего не менялось; $FINISH_STOPPED_MANUAL"
    fi
    if ! [[ $prev =~ $SHA_RE ]]; then
        abort_critical "КРИТИЧНО: окно остановки релиза ${psha:0:7}, но нет current — некуда запускать старый код ($what); ничего не менялось; $FINISH_STOPPED_MANUAL"
    fi
    log "окно остановки ($what): применены ли миграции релиза ${psha:0:7}?"
    stop_plan_state "$BASE/releases/$psha" || rc=$?
    case $rc in
        0) ;;
        1) abort_critical "КРИТИЧНО: не удалось определить, применены ли миграции релиза ${psha:0:7} (migrate --plan или state/prepared.plan; $what); ничего не менялось; $FINISH_STOPPED_MANUAL" ;;
        2) abort_critical "КРИТИЧНО: схема частично изменена, сервисы остановлены (применено $((STOP_PLAN_WANT - STOP_PLAN_HAVE)) из $STOP_PLAN_WANT миграций релиза ${psha:0:7}; $what); ничего не менялось; $FINISH_STOPPED_MANUAL" ;;
        *) abort_critical "КРИТИЧНО: план миграций релиза ${psha:0:7} больше подготовленного ($STOP_PLAN_HAVE > $STOP_PLAN_WANT) — неизвестно, что применено ($what); ничего не менялось; $FINISH_STOPPED_MANUAL" ;;
    esac
    inprogress_step restart
    if ! stop_window_start_old "$prev"; then
        abort_critical "КРИТИЧНО: state/maintenance не удалён — сервисы остановлены ($what); $ABORT_MANUAL"
    fi
    inprogress_step health
    if ! health_check "$prev"; then
        finish_with 4 critical "КРИТИЧНО: abort не помог — сервисы на старом коде ${prev:0:7} не поднялись ($HEALTH_REASON; $what); $ABORT_MANUAL"
    fi
    status_step health ok
    qcluster_line
}

# abort_prepared WHAT — отменить подготовленный релиз (state/prepared): при state/maintenance (или
# ABORT_FORCE_STOP_WINDOW=1) — сначала abort_stop_window (current = PREVIOUS); затем удаляется релиз prepared.sha (если он не
# current), state/prepared и state/prepared.plan. Миграции, применённые prepare, остаются: только
# расширяющие/reviewed (релиз с остановкой в prepare ничего не применял) — старый код с ними
# работает (спека, шаг 5).
abort_prepared() {
    local what=$1 psha
    psha=$(state_get prepared sha)
    log "abort: отменяется подготовленный релиз $(printf '%q' "$psha") ($what)"
    if [[ -e $STATE/maintenance || -L $STATE/maintenance || $ABORT_FORCE_STOP_WINDOW == 1 ]]; then
        abort_stop_window "$psha" "$PREVIOUS" "$what"
    fi
    if [[ $psha =~ $SHA_RE ]]; then
        if [[ $psha == "$(sha_of_current)" ]]; then
            extra_line "подготовленный релиз ${psha:0:7} — current: каталог релиза не удалён"
        fi
        abort_remove_release "$psha"
    else
        log 'abort: в state/prepared нет SHA — каталог релиза не удаляется'
    fi
    if ! rm -f -- "$STATE/prepared" "$STATE/prepared.plan"; then
        finish_with 4 critical "КРИТИЧНО: state/prepared не удалён ($what) — удалите state/prepared и state/prepared.plan вручную; $ABORT_MANUAL"
    fi
    log 'abort: state/prepared и state/prepared.plan удалены'
}

# rollback_implicit_abort — rollback при state/prepared (спека, шаг 0): сначала неявный abort
# подготовленного (без отдельного итога; безопасно — релиз с остановкой ничего не применял,
# обычный — только расширяющие/reviewed), затем обычный откат. Вызывается после preflight и
# direction: отказ отката (не из deployed, барьер, destructive-ok) ничего не трогает. Окно
# остановки (state/maintenance после провала finish) — правила «Провал»: применено хоть что-то —
# 4 critical, откат не выполняется.
rollback_implicit_abort() {
    local psha
    psha=$(state_get prepared sha)
    inprogress_step abort
    log "rollback: есть state/prepared — сначала неявный abort подготовленного релиза"
    abort_prepared "неявный abort перед откатом на ${SHA:0:7}"
    extra_line "неявный abort: подготовленный релиз ${psha:0:7} отменён перед откатом"
}

# abort_prepare SHA STEP — прерванный prepare (или только state/prepared — тогда STEP=abort):
# prepare current не меняет — без перезапуска. state/prepared уже разобран (abort_prepared в
# mode_abort); здесь удаляется собранный релиз SHA (если он не current).
abort_prepare() {
    local sha=$1 step=$2
    inprogress_step cleanup
    if [[ -e $BASE/releases/$sha || -L $BASE/releases/$sha ]]; then
        abort_remove_release "$sha"
    fi
    if [[ $step == abort ]]; then
        finish_with 0 aborted "abort: подготовленный релиз ${sha:0:7} отменён; current не менялся"
    fi
    finish_with 0 aborted "abort: прерванный prepare ${sha:0:7} (шаг $step) отменён, подготовленный релиз ${sha:0:7} отменён; current не менялся"
}

# abort_finish SHA PREV STEP — прерванный finish (спека, шаг 5; «Провал»). stop — из state/prepared
# (того же SHA); prepared уже нет (finish убит на cleanup после finish_record) — по state/barriers
# (SHA там ⇔ stop=1 и migrate прошёл). Решение — по STEP (step_at_or_after_switch, как Задача 13):
#  - fetch — finish ничего не начинал: удаляется только inprogress;
#  - stop=1 до переключения или rollback (это путь «ничего не применено — запуск на старом коде»
#    finish_failed_before_switch, а не автооткат: переключения не было, state/maintenance мог
#    остаться) — abort_stop_window: ничего не применено → флаг снят, сервисы на старом коде, 0;
#    иначе 4, всё как есть;
#  - stop=1 на переключении и позже — 4 critical без отката (старый код несовместим со схемой);
#  - stop=0 до переключения — удаляется только inprogress; на переключении и позже (в том числе
#    автооткат) — возврат на PREV с перезапуском и проверкой жизни (abort_switch_to).
# state/prepared и подготовленный релиз остаются (как при провале finish: повторить finish или
# abort); prepared уже нет — релиз удаляется после возврата.
abort_finish() {
    local sha=$1 prev=$2 step=$3 stop what keep=0
    what="прерванный finish ${sha:0:7}, шаг $step"
    if prepared_exists && [[ $(state_get prepared sha) == "$sha" ]]; then
        stop=$(state_get prepared stop)
        keep=1
    elif [[ -f $STATE/barriers ]] && grep -Fqx -- "$sha" "$STATE/barriers"; then
        stop=1
        log "abort: state/prepared ${sha:0:7} нет — stop=1 (SHA в state/barriers)"
    else
        stop=0
        log "abort: state/prepared ${sha:0:7} нет — stop=0 (SHA нет в state/barriers)"
    fi
    if [[ $stop != 0 && $stop != 1 ]]; then
        abort_critical "КРИТИЧНО: state/prepared не разобран (stop=$(printf '%q' "$stop")) — $what; ничего не менялось; $ABORT_MANUAL"
    fi
    log "abort: $what, stop=$stop"
    if [[ $step == fetch ]]; then
        inprogress_step cleanup
        finish_with 0 aborted "abort: $what — finish ничего не начинал; state/prepared остаётся — mode=finish или mode=abort"
    fi
    if [[ $stop == 1 ]]; then
        if [[ $step == rollback ]] || ! step_at_or_after_switch "$step"; then
            abort_stop_window "$sha" "$prev" "$what"
            finish_with 0 aborted "abort: $what — миграции релиза не применены, сервисы запущены на старом коде ${prev:0:7}; state/prepared остаётся — mode=finish или mode=abort"
        fi
        abort_critical "КРИТИЧНО: релиз с остановкой ${sha:0:7} прерван после migrate ($what) — abort не откатывает: старый код несовместим со схемой; довести вручную или восстановить дамп (backups/) — $ABORT_MANUAL"
    fi
    if ! step_at_or_after_switch "$step"; then
        inprogress_step cleanup
        finish_with 0 aborted "abort: $what — до переключения, прод не тронут; state/prepared остаётся — mode=finish или mode=abort"
    fi
    log "abort: шаг $step — переключение могло произойти: возврат на ${prev:0:7} с перезапуском и проверкой жизни"
    abort_switch_to "$prev" "$what"
    inprogress_step cleanup
    if ((keep)); then
        finish_with 0 aborted "abort: возврат на ${prev:0:7} ($what); state/prepared остаётся — mode=finish или mode=abort"
    fi
    abort_remove_release "$sha"
    finish_with 0 aborted "abort: возврат на ${prev:0:7} ($what)"
}

# abort — до шагов 1–3, переданный SHA игнорируется (только журнал). Прежний inprogress читается
# ДО записи своего; свой — mode=abort, step и aborting_mode/aborting_sha/aborting_previous/
# aborting_step (из прежних mode/sha/previous/step; прежний сам abort — его aborting_* без
# изменений), так что прерванный abort повторяется. Нет inprogress, но есть state/prepared — он
# разбирается как мёртвый prepare (aborting_mode=prepare, aborting_step=abort; решение плана 11).
# Нет ни того ни другого — 0 nothing-to-abort. Грязное дерево current — только предупреждение.
# Режимы: auto/bootstrap — abort_deploy; rollback — abort_rollback; prepare — abort_prepare;
# finish — abort_finish. Кроме finish (там prepared — часть его состояния), есть state/prepared —
# он тоже отменяется (abort_prepared) до разбора самого прерванного выката. SHA для итогового
# сообщения — то, к чему abort приводит.
mode_abort() {
    local a_mode a_sha a_prev a_step dirty
    log "abort: переданный SHA $SHA игнорируется — abort действует только по state/inprogress и state/prepared"
    if [[ ! -e $STATE/inprogress && ! -L $STATE/inprogress ]]; then
        if ! prepared_exists; then
            SHA=${PREVIOUS:-$SHA}
            abort_untouched 0 nothing-to-abort 'нечего отменять: нет ни state/inprogress, ни state/prepared'
        fi
        a_mode=prepare
        a_sha=$(state_get prepared sha)
        a_prev=$(state_get prepared previous)
        a_step=abort
        if ! [[ $a_sha =~ $SHA_RE && (-z $a_prev || $a_prev =~ $SHA_RE) ]]; then
            abort_untouched 4 critical "КРИТИЧНО: state/prepared не разобран (неверные sha или previous) — abort ничего не менял; $ABORT_MANUAL"
        fi
    else
        a_mode=$(state_get inprogress mode)
        if [[ $a_mode == abort ]]; then
            log 'abort: прерван прежний abort — продолжается то же восстановление (aborting_*)'
            a_mode=$(state_get inprogress aborting_mode)
            a_sha=$(state_get inprogress aborting_sha)
            a_prev=$(state_get inprogress aborting_previous)
            a_step=$(state_get inprogress aborting_step)
            # Прежний abort убит на запуске старого кода в окне остановки подготовленного релиза
            # (у finish abort_stop_window вызывается всегда, у прочих — только при state/maintenance,
            # которого после его удаления уже нет): окно разбирается снова.
            case $(state_get inprogress step) in
                restart | health)
                    if [[ $a_mode != finish ]]; then
                        ABORT_FORCE_STOP_WINDOW=1
                    fi
                    ;;
            esac
        else
            a_sha=$(state_get inprogress sha)
            a_prev=$(state_get inprogress previous)
            a_step=$(state_get inprogress step)
        fi
    fi
    log "abort: прерванный выкат: $(printf 'mode=%q sha=%q previous=%q step=%q' "$a_mode" "$a_sha" "$a_prev" "$a_step")"
    case $a_mode in
        auto | bootstrap | rollback | prepare | finish) ;;
        *)
            abort_untouched 4 critical "КРИТИЧНО: state/inprogress не разобран (mode $(printf '%q' "$a_mode")) — abort ничего не менял; $ABORT_MANUAL"
            ;;
    esac
    if ! [[ $a_sha =~ $SHA_RE && $a_step =~ ^[a-z-]+$ && (-z $a_prev || $a_prev =~ $SHA_RE) ]]; then
        abort_untouched 4 critical "КРИТИЧНО: state/inprogress не разобран (неверные sha, previous или step) — abort ничего не менял; $ABORT_MANUAL"
    fi
    if [[ $a_mode != rollback && -z $a_prev ]] && step_at_or_after_switch "$a_step"; then
        abort_untouched 4 critical "КРИТИЧНО: выкат ${a_sha:0:7} мог переключиться (шаг $a_step), но в state/inprogress нет previous — abort ничего не менял; $ABORT_MANUAL"
    fi

    # shellcheck disable=SC2034  # глобальная common.sh: её читает inprogress_write
    INPROGRESS_EXTRA=("aborting_mode=$a_mode" "aborting_sha=$a_sha" "aborting_previous=$a_prev"
        "aborting_step=$a_step")
    case $a_mode in
        rollback) SHA=$a_sha ;;
        prepare) SHA=${PREVIOUS:-$a_sha} ;;
        *) SHA=${a_prev:-$a_sha} ;;
    esac
    inprogress_step abort
    if [[ -d $BASE/current ]]; then
        if ! dirty=$(dirty_tree "$BASE/current"); then
            dirty='(git status в current не выполнился)'
        fi
        if [[ -n $dirty ]]; then
            log "current не чист:"$'\n'"$dirty"
            extra_line "предупреждение: в current изменены файлы (abort их не трогает):"$'\n'"$dirty"
        fi
    fi
    if [[ $a_mode != finish ]] && prepared_exists; then
        abort_prepared "abort подготовленного релиза"
    fi
    case $a_mode in
        rollback) abort_rollback "$a_sha" "$a_step" ;;
        prepare) abort_prepare "$a_sha" "$a_step" ;;
        finish) abort_finish "$a_sha" "$a_prev" "$a_step" ;;
        *) abort_deploy "$a_sha" "$a_prev" "$a_step" ;;
    esac
}

# --------------------------------------------------------------------------------------
# prepare (спека «Исполнитель», шаги 0 и 5; «Релиз с остановкой»)
# --------------------------------------------------------------------------------------

readonly PREPARED_HOWTO='выполните шаги из deploy/manual/… и Run workflow mode=finish (или mode=abort)'

# prepared_record STOP — state/prepared.plan (копия плана этого запуска), затем state/prepared
# (sha, previous, stop, executor_sha) — маркер пишется последним. Сбой — выход 1, оба удалены.
prepared_record() {
    local stop=$1 executor=$EXECUTOR_SHA
    if ! [[ $executor =~ $SHA_RE ]]; then
        log "prepare: executor_sha запуска «$executor» не SHA — в state/prepared пишется $SHA"
        executor=$SHA
    fi
    if ! cp -- "$PLAN_FILE" "$STATE/prepared.plan.tmp" || ! mv -f -- "$STATE/prepared.plan.tmp" "$STATE/prepared.plan" ||
        ! state_write prepared "sha=$SHA" "previous=$PREVIOUS" "stop=$stop" "executor_sha=$executor"; then
        rm -f -- "$STATE/prepared.plan.tmp" "$STATE/prepared.plan" "$STATE/prepared.tmp" "$STATE/prepared"
        return 1
    fi
    return 0
}

# prepare (шаг 5): [шаг 0: есть prepared — 2 refused] → шаги 1–3 как у auto (только вперёд,
# first-parent; шаг 4 hold не применяется) → сборка → проверка миграций (разрушающая с отметкой
# допустима) → план → бэкап (всегда) → migrate (только stop=0) → state/prepared → 6 prepared.
# current не меняется, ничего не перезапускается. Провал до записи prepared — fail_before_switch.
mode_prepare() {
    local p files f body
    if prepared_exists; then
        p=$(state_get prepared sha)
        finish_with 2 refused "отказ: уже подготовлен релиз ${p:0:7} — mode=finish или mode=abort"
    fi
    preflight
    direction
    build_release "$SHA"
    migrate_release "$BASE/releases/$SHA" "$PREVIOUS" "$SHA"
    if ! prepared_record "$STOP_RELEASE"; then
        fail_before_switch not-deployed "prepare: не записан state/prepared — релиз ${SHA:0:7} не подготовлен"
    fi
    log "prepare: state/prepared записан (stop=$STOP_RELEASE)"
    # Ручные шаги — в сообщение (как у задержки); сбой git — только строка.
    if files=$(manual_files "$PREVIOUS" "$SHA"); then
        while IFS= read -r f; do
            [[ -n $f ]] || continue
            body=$(git_repo show "$SHA:$f" 2>/dev/null) || body='(не прочитан)'
            extra_line "── $f ──"$'\n'"$body"
        done <<<"$files"
    else
        extra_line 'не удалось получить список deploy/manual/ — проверьте его вручную'
    fi
    finish_with 6 prepared "подготовлен ${SHA:0:7} (stop=$STOP_RELEASE): $PREPARED_HOWTO"
}

# --------------------------------------------------------------------------------------
# finish (спека «Исполнитель», шаги 0 и 5; «Провал»; «Релиз с остановкой»)
# --------------------------------------------------------------------------------------

readonly FINISH_REMINDER='пуши, задержанные во время ручного релиза, сами не выкатятся — Run workflow mode=auto (голова main)'
readonly FINISH_CHANGED_TEXT='после prepare текущий релиз сменился — abort и prepare заново'
readonly FINISH_STOPPED_MANUAL='state/maintenance оставлен, сервисы не запускаются — довести finish (Run workflow mode=finish) или восстановить дамп (backups/): SETUP.txt, «Ручное восстановление»'

# FINISH_STOP — stop из state/prepared; FINISH_STOPPED=1 — state/maintenance записан и остановка
# начата: провал до переключения разбирается по применённым миграциям.
FINISH_STOP=0 FINISH_STOPPED=0

# barriers_add SHA — дописать SHA в state/barriers (только дописывается; повтор не дублируется).
barriers_add() {
    if [[ -f $STATE/barriers ]] && grep -Fqx -- "$1" "$STATE/barriers"; then
        return 0
    fi
    printf '%s\n' "$1" >>"$STATE/barriers"
}

# finish_record SHA — успех finish (из on_success, после записи в state/deployed): stop=1 — SHA в
# state/barriers (уже записан finish_stopped после migrate; barriers_add не дублирует — здесь
# страховка); state/prepared и state/prepared.plan удаляются (но при stop=1 и сбое записи барьера —
# остаются, см. ниже); в сообщение — напоминание о задержанных пушах.
finish_record() {
    local sha=$1
    if [[ $FINISH_STOP == 1 ]] && ! barriers_add "$sha"; then
        # state/prepared остаётся: без него abort выводит stop из state/barriers, и релиз с
        # остановкой без барьера был бы принят за stop=0 (инвариант «нет prepared ⇒ stop=0 или
        # SHA в barriers»).
        log "SHA $sha не записан в state/barriers — state/prepared оставлен"
        extra_line "SHA не записан в state/barriers — допишите его вручную: иначе rollback назад через этот релиз с остановкой не будет отклонён"
        extra_line "state/prepared оставлен (auto задержан): после записи SHA в state/barriers выполните mode=abort"
        extra_line "$FINISH_REMINDER"
        return 0
    fi
    if ! rm -f -- "$STATE/prepared" "$STATE/prepared.plan"; then
        log 'state/prepared не удалён'
        extra_line 'state/prepared не удалён — удалите вручную, иначе auto задерживается'
    fi
    extra_line "$FINISH_REMINDER"
}

# Окно остановки — общее для finish (провал до переключения) и abort (прерванный finish со stop,
# state/maintenance при state/prepared, неявный abort в rollback).
STOP_PLAN_WANT='' STOP_PLAN_HAVE=''

# stop_plan_state REL — применены ли миграции подготовленного релиза REL (решение плана 14): строки
# `migrate --plan` REL против строк state/prepared.plan → STOP_PLAN_WANT, STOP_PLAN_HAVE. Выход:
# 0 — ничего не применено (строк столько же); 1 — план или prepared.plan не получены; 2 — применена
# часть (строк меньше); 3 — строк больше (неизвестно, что применено).
stop_plan_state() {
    local plan
    STOP_PLAN_HAVE=''
    STOP_PLAN_WANT=$(grep -c . "$STATE/prepared.plan" 2>/dev/null || true)
    if ! [[ $STOP_PLAN_WANT =~ ^[0-9]+$ ]] || ! plan=$(migration_plan "$1"); then
        return 1
    fi
    STOP_PLAN_HAVE=$(grep -c . <<<"$plan" || true)
    log "окно остановки: в плане осталось $STOP_PLAN_HAVE из $STOP_PLAN_WANT миграций подготовленного релиза"
    if ((STOP_PLAN_HAVE < STOP_PLAN_WANT)); then
        return 2
    fi
    if ((STOP_PLAN_HAVE > STOP_PLAN_WANT)); then
        return 3
    fi
    return 0
}

# stop_window_start_old PREV — выход из окна остановки на старом коде PREV (миграции релиза не
# применены): state/maintenance удаляется ДО запуска (иначе ExecStartPre не даст юнитам подняться),
# затем start_services (сбой — только журнал: решит проверка жизни). 1 — state/maintenance не
# удалён (ничего не запускалось).
stop_window_start_old() {
    if ! rm -f -- "$STATE/maintenance"; then
        return 1
    fi
    log "окно остановки: миграции не применены — state/maintenance удалён, запуск на ${1:0:7}"
    if ! start_services; then
        log 'запуск на старом коде выполнен не полностью — решит проверка жизни'
    fi
    return 0
}

# finish_failed_before_switch WORD TEXT — провал finish до переключения (через fail_before_switch;
# подготовленный релиз и state/prepared не удаляются). Без остановки — итог WORD (код как у
# fail_before_switch). Со stop (сервисы остановлены): план `migrate --plan` релиза сравнивается
# с state/prepared.plan (решение плана 14): столько же строк — ничего не применено: maintenance
# удаляется, сервисы запускаются на старом коде, проверка жизни previous → 3 not-deployed;
# меньше — 4 critical, сервисы остановлены, maintenance и prepared остаются; план не получен или
# строк больше — то же 4 (неизвестно, что применено).
finish_failed_before_switch() {
    local word=$1 text=$2 code=3 failed=$CUR_STEP rc=0
    case $word in
        refused) code=2 ;;
        held) code=5 ;;
        *) word=not-deployed ;;
    esac
    if [[ $FINISH_STOPPED != 1 ]]; then
        finish_with "$code" "$word" "$text"
    fi
    if [[ -n $CUR_STEP && $STEP_REPORTED != "$CUR_STEP" ]]; then
        status_step "$CUR_STEP" fail
    fi
    log "finish со stop: провал до переключения (шаг $failed: $text) — применены ли миграции релиза?"
    stop_plan_state "$BASE/releases/$SHA" || rc=$?
    case $rc in
        0) ;;
        1) finish_with 4 critical "КРИТИЧНО: не удалось определить, применены ли миграции релиза ${SHA:0:7} (migrate --plan или state/prepared.plan); шаг $failed: $text; $FINISH_STOPPED_MANUAL" ;;
        2) finish_with 4 critical "КРИТИЧНО: схема частично изменена, сервисы остановлены (применено $((STOP_PLAN_WANT - STOP_PLAN_HAVE)) из $STOP_PLAN_WANT миграций релиза ${SHA:0:7}; шаг $failed: $text); $FINISH_STOPPED_MANUAL" ;;
        *) finish_with 4 critical "КРИТИЧНО: план миграций релиза ${SHA:0:7} больше подготовленного ($STOP_PLAN_HAVE > $STOP_PLAN_WANT) — неизвестно, что применено; шаг $failed: $text; $FINISH_STOPPED_MANUAL" ;;
    esac

    # Ничего не применено: запуск на старом коде (current не менялся).
    inprogress_step rollback
    if ! stop_window_start_old "$PREVIOUS"; then
        finish_with 4 critical "КРИТИЧНО: state/maintenance не удалён — сервисы остановлены (finish ${SHA:0:7}, шаг $failed: $text); SETUP.txt, «Ручное восстановление»"
    fi
    if ! health_check "$PREVIOUS"; then
        finish_with 4 critical "КРИТИЧНО: сервисы на старом коде ${PREVIOUS:0:7} не поднялись ($HEALTH_REASON); finish ${SHA:0:7} не выкачен (шаг $failed: $text); SETUP.txt, «Ручное восстановление»"
    fi
    status_step rollback ok
    qcluster_line
    finish_with 3 not-deployed "не выкачено, сервисы перезапущены на старом коде ${PREVIOUS:0:7} (finish ${SHA:0:7}, шаг $failed: $text); state/prepared остаётся — повторите mode=finish или mode=abort"
}

# finish_stopped REL — finish со stop: state/maintenance (до остановки: ExecStartPre не даст юнитам
# подняться) → остановка qcluster, cargointer, cargointer-bot → бэкап → migrate → переключение
# без отката (switch_release_stopped). Провал до переключения — fail_before_switch →
# finish_failed_before_switch.
finish_stopped() {
    local rel=$1
    inprogress_step stop-services
    if ! state_write maintenance "sha=$SHA" "runid=$RUNID"; then
        rm -f -- "$STATE/maintenance.tmp"
        finish_with 3 not-deployed "finish: не записан state/maintenance — сервисы не останавливались, ${SHA:0:7} не выкачен"
    fi
    FINISH_STOPPED=1
    log 'state/maintenance записан — остановка сервисов'
    if ! stop_services; then
        fail_before_switch not-deployed 'остановка сервисов не удалась'
    fi
    status_step stop-services ok
    backup_db
    apply_migrations "$rel"
    # migrate прошёл (step=migrate ok) — схема изменена: барьер сразу, а не только при успехе,
    # иначе после 4 critical / interrupted rollback назад на старый код не был бы отклонён.
    if ! barriers_add "$SHA"; then
        log "SHA $SHA не записан в state/barriers после migrate"
        extra_line "SHA не записан в state/barriers — допишите его вручную: иначе rollback назад через этот релиз с остановкой не будет отклонён"
    fi
    switch_release_stopped "$rel" "$SHA"
}

# finish (до шагов 1–3; направление и задержка проверены в prepare): нет state/prepared или
# sha ≠ prepared.sha → 2; current ≠ prepared.previous → 2 «после prepare текущий релиз сменился».
# stop=0 — переключение как в auto (провал — автооткат на prepared.previous, 3/4); stop=1 —
# finish_stopped. Успех — on_success … finished (finish_record).
mode_finish() {
    local p_sha p_prev p_stop rel
    if ! prepared_exists; then
        finish_with 2 refused 'отказ: finish без state/prepared — сначала prepare'
    fi
    p_sha=$(state_get prepared sha)
    p_prev=$(state_get prepared previous)
    p_stop=$(state_get prepared stop)
    if [[ $SHA != "$p_sha" ]]; then
        finish_with 2 refused "отказ: finish ${SHA:0:7}, а подготовлен ${p_sha:0:7} — mode=finish с его SHA (или mode=abort)"
    fi
    if [[ -z $PREVIOUS || $PREVIOUS != "$p_prev" ]]; then
        finish_with 2 refused "отказ: $FINISH_CHANGED_TEXT (prepare: ${p_prev:0:7}, current: ${PREVIOUS:-нет})"
    fi
    if [[ $p_stop != 0 && $p_stop != 1 ]]; then
        finish_with 2 refused "отказ: state/prepared не разобран (stop=$(printf '%q' "$p_stop")) — abort и prepare заново"
    fi
    rel="$BASE/releases/$SHA"
    if [[ ! -d $rel || ! -e $rel/.venv/bin/python ]]; then
        finish_with 2 refused "отказ: нет собранного релиза ${SHA:0:7} — abort и prepare заново"
    fi
    if [[ $p_stop == 1 && ! -r $STATE/prepared.plan ]]; then
        finish_with 2 refused 'отказ: нет state/prepared.plan — abort и prepare заново'
    fi
    FINISH_STOP=$p_stop
    log "finish ${SHA:0:7}: stop=$p_stop, previous ${PREVIOUS:0:7}"
    if [[ $p_stop == 1 ]]; then
        finish_stopped "$rel"
    else
        switch_release "$rel" "$PREVIOUS" "$SHA"
    fi
    on_success "$SHA" finished
}
