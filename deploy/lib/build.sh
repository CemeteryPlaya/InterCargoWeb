#!/usr/bin/env bash
# deploy/lib/build.sh — сборка релиза (спека «Исполнитель», шаг 6), провал до переключения,
# хранение старых релизов и venv (спека «Раскладка»). Подключается deploy/deploy.sh после common.sh.
#
# Релиз: releases/<sha> — git worktree коммита; ссылки SHARED_LINKS → ../../shared/<имя>;
# .venv → ../../venvs/<hash> (hash — первые 16 hex sha256(requirements.txt + constraints.txt),
# venv готов только с .complete); REVISION = sha; static/ — collectstatic этого релиза.
# Работающие процессы сборка не трогает. Дочерние процессы, которые могут пережить шаг (git с
# хуками и auto-gc, pip, manage.py), запускаются с закрытым fd 9: блокировку держит только
# исполнитель.
set -Eeuo pipefail

# fail_before_switch WORD TEXT — провал до переключения: собранный релиз SHA (если он не current)
# удаляется (`git worktree remove --force` + `prune`), затем итог. WORD → код: not-deployed — 3,
# refused — 2, held — 5 (последние два — для проверок миграций, Задача 11).
# finish: подготовленный релиз не удаляется, решает finish_failed_before_switch (modes.sh;
# со stop — правила «Провал» релиза с остановкой).
fail_before_switch() {
    local word=$1 text=$2 code=3
    if [[ $MODE == finish ]]; then
        finish_failed_before_switch "$word" "$text"
    fi
    case $word in
        not-deployed) code=3 ;;
        refused) code=2 ;;
        held) code=5 ;;
        *)
            log "fail_before_switch: неизвестное слово «$word» — итог not-deployed"
            word=not-deployed
            ;;
    esac
    if [[ $SHA =~ $SHA_RE && $SHA != "$(sha_of_current)" ]]; then
        remove_release "$SHA" || true
    fi
    finish_with "$code" "$word" "$text"
}

# remove_release SHA — удалить релиз через git (не rm -rf: в repo.git остались бы записи
# worktree); каталог, который git не считает worktree, удаляется rm -rf. Затем prune. Сбой — журнал.
# Релиз current (из него работают юниты) не удаляется никогда: журнал и выход 1.
remove_release() {
    local rel="$BASE/releases/$1"
    if [[ -n $1 && $1 == "$(sha_of_current)" ]]; then
        log "отказ: релиз $1 — current, не удаляется"
        return 1
    fi
    if [[ -e $rel || -L $rel ]]; then
        if ! git_repo worktree remove --force "$rel" 9>&-; then
            log "git worktree remove $rel не удался — удаляю каталог"
            rm -rf -- "$rel" || log "не удалось удалить $rel"
        fi
    fi
    git_repo worktree prune 9>&- || log 'git worktree prune не удался'
    return 0
}

# release_clean REL SHA — каталог REL — worktree на SHA без изменений (git status --porcelain пуст;
# ссылки и сборка игнорируются .gitignore).
release_clean() {
    local head out
    head=$(git --no-optional-locks -C "$1" rev-parse HEAD 2>/dev/null) || return 1
    [[ $head == "$2" ]] || return 1
    out=$(git --no-optional-locks -C "$1" status --porcelain --untracked-files=all 2>/dev/null) || return 1
    [[ -z $out ]]
}

# deps_hash REL — имя venv релиза.
deps_hash() {
    local h
    h=$(cat "$1/requirements.txt" "$1/constraints.txt" | sha256sum) || return 1
    h=${h:0:16}
    [[ $h =~ ^[0-9a-f]{16}$ ]] || return 1
    printf '%s\n' "$h"
}

# build_venv REL HASH — venvs/HASH готов (.complete) или собирается заново.
build_venv() {
    local rel=$1 venv="$BASE/venvs/$2" py
    if [[ -f $venv/.complete ]]; then
        log "venv $2 готов — переиспользуется"
        return 0
    fi
    py=$(conf_get PYTHON_BIN /usr/bin/python3)
    log "venv $2: создаётся заново ($py)"
    rm -rf -- "$venv" || return 1
    mkdir -p "$BASE/venvs" || return 1
    "$py" -m venv "$venv" 9>&- || return 1
    (cd "$rel" && nice -n 10 ionice -c3 "$venv/bin/python" -m pip install \
        -r requirements.txt -c constraints.txt 9>&-) || return 1
    touch "$venv/.complete"
}

# build_release SHA — шаг 6: releases/SHA собран (см. шапку). Любой провал — fail_before_switch
# (3 not-deployed); TERM — между частями шага (check_term). Успех — строка «step=build ok».
build_release() {
    local sha=$1 rel="$BASE/releases/$1" free min name hash
    local links=()
    inprogress_step build
    # Первый внешний вызов шага — df (на нём сигнальный крючок тестов HUP/TERM).
    free=$(df -Pk "$BASE" 9>&- | awk 'NR == 2 { print $4 }') || free=''
    min=$(conf_num MIN_FREE_KB_BUILD 1572864)
    min=${min%%.*}
    check_term
    if ! [[ $free =~ ^[0-9]+$ ]]; then
        fail_before_switch not-deployed "сборка: не удалось узнать свободное место в $BASE (df)"
    fi
    if ((free < min)); then
        fail_before_switch not-deployed "сборка: мало места в $BASE: свободно $free КБ, нужно не меньше $min КБ"
    fi
    if [[ ! -r $ENV_FILE ]]; then
        fail_before_switch not-deployed "сборка: не читается $ENV_FILE (shared/.env)"
    fi

    # worktree: есть и чист — переиспользовать; иначе пересоздать.
    if [[ -e $rel || -L $rel ]]; then
        if release_clean "$rel" "$sha"; then
            log "релиз $rel уже есть и чист — переиспользуется"
        elif [[ $sha == "$(sha_of_current)" ]]; then
            fail_before_switch not-deployed "сборка: релиз $sha — current и не чист; работающий релиз не пересоздаётся"
        else
            log "релиз $rel есть, но не чист (или не worktree $sha) — пересоздаётся"
            if ! remove_release "$sha"; then
                fail_before_switch not-deployed "сборка: не удалён прежний релиз $rel"
            fi
        fi
    fi
    if [[ ! -e $rel ]]; then
        git_repo worktree prune 9>&- || true
        if ! git_repo -c gc.auto=0 -c maintenance.auto=false worktree add --detach "$rel" "$sha" 9>&-; then
            fail_before_switch not-deployed "сборка: git worktree add $rel не удался"
        fi
    fi
    check_term

    # Ссылки на общее, затем .env релиза должен читаться (ссылка разрешается).
    read -r -a links <<<"$(conf_get SHARED_LINKS '.env logs bot.log')"
    for name in "${links[@]}"; do
        if [[ $name == */* || $name == . || $name == .. ]]; then
            fail_before_switch not-deployed "сборка: неверное имя в SHARED_LINKS: $name"
        fi
        if ! ln -sfnT "../../shared/$name" "$rel/$name"; then
            fail_before_switch not-deployed "сборка: не создана ссылка $rel/$name"
        fi
    done
    if [[ ! -r $rel/.env ]]; then
        fail_before_switch not-deployed "сборка: не читается $rel/.env (ссылка на shared/.env)"
    fi

    # venv по хэшу зависимостей.
    if ! hash=$(deps_hash "$rel"); then
        fail_before_switch not-deployed "сборка: нет requirements.txt или constraints.txt в $rel"
    fi
    if ! build_venv "$rel" "$hash"; then
        fail_before_switch not-deployed "сборка: venv $hash не собран (pip install -r requirements.txt -c constraints.txt)"
    fi
    if ! ln -sfnT "../../venvs/$hash" "$rel/.venv"; then
        fail_before_switch not-deployed "сборка: не создана ссылка $rel/.venv"
    fi
    check_term

    if ! printf '%s\n' "$sha" >"$rel/REVISION"; then
        fail_before_switch not-deployed "сборка: не записан $rel/REVISION"
    fi
    if ! manage "$rel" check --deploy --fail-level ERROR; then
        fail_before_switch not-deployed "сборка: manage.py check --deploy --fail-level ERROR не прошёл"
    fi
    check_term

    # Статика релиза и права для Nginx: каталоги 755, файлы 644.
    if ! mkdir -p "$rel/static" ||
        ! STATIC_ROOT="$rel/static" manage_heavy "$rel" collectstatic --noinput; then
        fail_before_switch not-deployed "сборка: collectstatic не прошёл"
    fi
    if ! find "$rel/static" -type d -exec chmod 755 {} + ||
        ! find "$rel/static" -type f -exec chmod 644 {} + ||
        ! chmod 755 "$BASE" "$BASE/releases" "$rel"; then
        fail_before_switch not-deployed "сборка: не выставлены права статики (755/644)"
    fi
    status_step build ok
    log "релиз ${sha:0:7} собран: $rel (venv $hash)"
}

# cleanup_old_releases — хранение: остаются current, предыдущий (последний SHA state/deployed,
# не равный current) и KEEP_RELEASES последних (по времени изменения каталога); прочие релизы —
# `git worktree remove --force` + `git worktree prune`. venv, на которые не ссылается ни один
# оставшийся релиз, удаляются, кроме KEEP_RELEASES последних. Сбои — только в журнал.
cleanup_old_releases() {
    local keep cur prev='' line name n=0 target
    local -A keep_rel=() keep_venv=()
    keep=$(conf_num KEEP_RELEASES 3)
    keep=${keep%%.*}
    cur=$(sha_of_current)
    if [[ -f $STATE/deployed ]]; then
        while IFS= read -r line; do
            if [[ $line =~ $SHA_RE && $line != "$cur" ]]; then
                prev=$line
            fi
        done <"$STATE/deployed"
    fi
    [[ -z $cur ]] || keep_rel[$cur]=1
    [[ -z $prev ]] || keep_rel[$prev]=1

    while IFS= read -r name; do
        [[ $name =~ $SHA_RE ]] || continue
        n=$((n + 1))
        if ((n <= keep)); then
            keep_rel[$name]=1
        fi
        if [[ -z ${keep_rel[$name]-} ]]; then
            log "хранение: удаляется релиз $name"
            remove_release "$name" || true
        fi
    done < <(find "$BASE/releases" -mindepth 1 -maxdepth 1 -type d -printf '%T@ %f\n' 2>/dev/null |
        sort -rn | cut -d ' ' -f 2)
    git_repo worktree prune 9>&- || log 'git worktree prune не удался'

    for name in "${!keep_rel[@]}"; do
        target=$(readlink "$BASE/releases/$name/.venv" 2>/dev/null) || continue
        keep_venv[${target##*/}]=1
    done
    n=0
    while IFS= read -r name; do
        [[ $name =~ ^[0-9a-f]{16}$ ]] || continue
        n=$((n + 1))
        if ((n <= keep)) || [[ -n ${keep_venv[$name]-} ]]; then
            continue
        fi
        log "хранение: удаляется venv $name"
        rm -rf -- "${BASE:?}/venvs/$name" || log "не удалось удалить venv $name"
    done < <(find "$BASE/venvs" -mindepth 1 -maxdepth 1 -type d -printf '%T@ %f\n' 2>/dev/null |
        sort -rn | cut -d ' ' -f 2)
    return 0
}
