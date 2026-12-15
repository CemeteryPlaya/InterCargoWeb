#!/usr/bin/env bash
# Задача validate workflow .github/workflows/ci.yml: проверка вводов до любых секретов.
#
#   bash deploy/ci_validate.sh
#
# Входы — только переменные окружения (workflow передаёт их через env:, никогда через
# подстановку ${{ }} в текст скрипта):
#   EVENT_NAME   github.event_name: pull_request | push | workflow_dispatch
#   INPUT_SHA    inputs.sha  (только workflow_dispatch; пусто — голова, HEAD_SHA)
#   INPUT_MODE   inputs.mode (только workflow_dispatch; auto|prepare|finish|abort|rollback)
#   HEAD_SHA     github.sha
#   PR_BASE_SHA  github.event.pull_request.base.sha (pull_request)
#   PUSH_BEFORE  github.event.before (push; 40 нулей — новой ветки/первого пуша — пропуск)
#
# Выход: в $GITHUB_OUTPUT дописываются три строки — sha=<40 hex>, mode=<режим>,
# base=<40 hex или пусто> (пусто — сравнение с базой пропускается: ручной запуск, нулевой
# before). Для push и pull_request mode всегда auto, вводы workflow_dispatch не читаются.
#
# Ошибка — строка «::error::<причина>» в stdout и выход 1; GITHUB_OUTPUT при этом не
# трогается. Отвергнутое значение НЕ печатается: репозиторий публичный, ввод может быть
# попыткой инъекции (в том числе команд workflow вида «::…::» или переводов строк).
set -Eeuo pipefail
# Диапазоны [0-9a-f] — побайтно, без сюрпризов локали.
export LC_ALL=C

readonly ZERO_SHA=0000000000000000000000000000000000000000

die() {
    printf '::error::%s\n' "$1"
    exit 1
}

is_sha() {
    [[ $1 =~ ^[0-9a-f]{40}$ ]]
}

main() {
    local event=${EVENT_NAME-} sha mode base=''

    [[ -n ${GITHUB_OUTPUT-} ]] || die 'validate: не задан GITHUB_OUTPUT (скрипт запускается только в GitHub Actions)'

    case $event in
        workflow_dispatch)
            sha=${INPUT_SHA-}
            [[ -n $sha ]] || sha=${HEAD_SHA-}
            mode=${INPUT_MODE-}
            case $mode in
                auto | prepare | finish | abort | rollback) ;;
                *) die 'ввод mode отклонён: допустимы только значения из списка (auto/prepare/finish/abort/rollback)' ;;
            esac
            ;;
        push)
            sha=${HEAD_SHA-}
            mode=auto
            base=${PUSH_BEFORE-}
            [[ $base != "$ZERO_SHA" ]] || base=''
            if [[ -n $base ]] && ! is_sha "$base"; then
                die 'github.event.before отклонён: ожидался SHA коммита (40 символов 0-9a-f)'
            fi
            ;;
        pull_request)
            sha=${HEAD_SHA-}
            mode=auto
            base=${PR_BASE_SHA-}
            is_sha "$base" || die 'pull_request.base.sha отклонён: ожидался SHA коммита (40 символов 0-9a-f)'
            ;;
        *)
            die 'событие не поддерживается: workflow запускается только pull_request, push и workflow_dispatch'
            ;;
    esac

    is_sha "$sha" ||
        die 'ввод sha отклонён: нужен полный SHA коммита — ровно 40 символов 0-9a-f (пусто — голова ветки)'

    printf 'sha=%s\nmode=%s\nbase=%s\n' "$sha" "$mode" "$base" >>"$GITHUB_OUTPUT"
}

main "$@"
