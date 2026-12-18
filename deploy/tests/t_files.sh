#!/usr/bin/env bash
# Тесты серверных файлов и runbook выката (Задача 16): sudoers, logrotate, пример конфига,
# шаблон ручных шагов, deploy/SETUP.txt. Только чтение файлов репозитория ($REPO_ROOT).
# Раннер: bash deploy/tests/test_deploy.sh files

# _tf_path REL — абсолютный путь файла репозитория; файла нет — провал.
_tf_path() {
    local p="$REPO_ROOT/$1"
    [[ -f $p ]] || fail "нет файла $1"
    printf '%s\n' "$p"
}

# _tf_fact KEY — значение KEY= из deploy/stage0/facts.txt (как conf_get: последняя строка).
_tf_fact() {
    local f line
    f=$(_tf_path deploy/stage0/facts.txt)
    line=$(grep -E "^$1=" "$f" | tail -n 1) || true
    printf '%s\n' "${line#*=}"
}

# _tf_meaningful FILE — строки FILE без комментариев (#…) и пустых.
_tf_meaningful() {
    grep -Ev '^[[:space:]]*(#|$)' "$1" || true
}

# _tf_no_cr FILE — в файле нет CR (LF-окончания: файл читают bash, sudo, logrotate на Ubuntu).
_tf_no_cr() {
    if grep -q $'\r' "$1"; then
        fail "в $1 есть CR — нужны LF-окончания строк"
    fi
    return 0
}

t_files_sudoers_exactly_six_rules() {
    local f rules want got n
    f=$(_tf_path deploy/sudoers.cargointer-deploy)
    _tf_no_cr "$f"
    rules=$(_tf_meaningful "$f")
    n=$(printf '%s\n' "$rules" | grep -c .) || true
    assert_eq 6 "$n" "значимых строк в sudoers"
    n=$(printf '%s\n' "$rules" | grep -c 'NOPASSWD:') || true
    assert_eq 6 "$n" "строк NOPASSWD"
    if grep -q '\*' "$f"; then
        fail "в sudoers есть «*» — шаблоны запрещены: $(grep -m 1 '\*' "$f")"
    fi
    if printf '%s\n' "$rules" | grep -Eq 'restart cargointer-qcluster([[:space:]]|$)'; then
        fail 'в sudoers есть блокирующий restart cargointer-qcluster (нужен только --no-block)'
    fi
    # Ровно команды switch.sh (restart_services, stop_services) — сравнение множеств.
    want=$(printf '%s\n' \
        '<APP_USER> ALL=(root) NOPASSWD: /usr/bin/systemctl restart cargointer' \
        '<APP_USER> ALL=(root) NOPASSWD: /usr/bin/systemctl restart cargointer-bot' \
        '<APP_USER> ALL=(root) NOPASSWD: /usr/bin/systemctl restart --no-block cargointer-qcluster' \
        '<APP_USER> ALL=(root) NOPASSWD: /usr/bin/systemctl stop cargointer-qcluster' \
        '<APP_USER> ALL=(root) NOPASSWD: /usr/bin/systemctl stop cargointer' \
        '<APP_USER> ALL=(root) NOPASSWD: /usr/bin/systemctl stop cargointer-bot' | sort)
    got=$(printf '%s\n' "$rules" | sed -E 's/[[:space:]]+/ /g; s/ $//' | sort)
    assert_eq "$want" "$got" "правила sudoers"
    # Команды правил — дословно те, что вызывает исполнитель (deploy/lib/switch.sh).
    local sw="$REPO_ROOT/deploy/lib/switch.sh" cmd
    while IFS= read -r cmd; do
        cmd=${cmd#*NOPASSWD: }
        case $cmd in
            '/usr/bin/systemctl restart '*)
                grep -qF -- "sudo -n $cmd 9>&-" "$sw" || fail "команды «$cmd» нет в switch.sh"
                ;;
            '/usr/bin/systemctl stop '*)
                # shellcheck disable=SC2016  # ищется буквальный текст switch.sh: stop "$u"
                grep -qF -- 'sudo -n /usr/bin/systemctl stop "$u"' "$sw" || fail "в switch.sh нет stop \"\$u\""
                grep -qF -- 'for u in cargointer-qcluster cargointer cargointer-bot; do' "$sw" ||
                    fail 'в switch.sh другой список юнитов stop_services'
                ;;
            *) fail "неожиданная команда sudoers: $cmd" ;;
        esac
    done <<<"$rules"
    return 0
}

t_files_logrotate_fields() {
    local f body
    f=$(_tf_path deploy/logrotate.conf)
    _tf_no_cr "$f"
    body=$(_tf_meaningful "$f")
    printf '%s\n' "$body" >"$T/logrotate"
    assert_grep "$T/logrotate" '^<BASE>/shared/logs/deploy\.log[[:space:]]*\{$'
    assert_grep "$T/logrotate" '^[[:space:]]+size 10M$'
    assert_grep "$T/logrotate" '^[[:space:]]+rotate 5$'
    assert_grep "$T/logrotate" '^[[:space:]]+copytruncate$'
    assert_grep "$T/logrotate" '^[[:space:]]+missingok$'
    assert_grep "$T/logrotate" '^[[:space:]]+notifempty$'
    assert_grep "$T/logrotate" '^[[:space:]]+compress$'
    assert_grep "$T/logrotate" '^[[:space:]]+su <APP_USER> <APP_USER>$'
    assert_grep "$T/logrotate" '^\}$'
    # Подстановка из SETUP.txt (sed по фактам) не оставляет плейсхолдеров.
    sed "s|<BASE>|$(_tf_fact BASE)|g; s|<APP_USER>|$(_tf_fact APP_USER)|g" "$f" >"$T/logrotate.sub"
    assert_no_grep "$T/logrotate.sub" '<[A-Z_]+>'
    assert_grep "$T/logrotate.sub" "^$(_tf_fact BASE)/shared/logs/deploy\.log"
    return 0
}

t_files_template_sections() {
    local f
    f=$(_tf_path deploy/manual/TEMPLATE.txt)
    _tf_no_cr "$f"
    # Заголовки разделов — отдельными строками; «Между…» идёт раньше «После…».
    assert_grep "$f" '^Между prepare и finish$'
    assert_grep "$f" '^После finish$'
    local a b
    a=$(grep -n -m 1 '^Между prepare и finish$' "$f" | cut -d: -f1)
    b=$(grep -n -m 1 '^После finish$' "$f" | cut -d: -f1)
    ((a < b)) || fail "в TEMPLATE.txt раздел «После finish» раньше «Между prepare и finish»"
    assert_grep "$f" 'sudo -u <APP_USER> env DJANGO_SETTINGS_MODULE=cargo\.settings <BASE>/releases/<sha>/\.venv/bin/python <BASE>/releases/<sha>/manage\.py '
    assert_grep "$f" 'destructive-ok'
    # Команды (путь …/manage.py) — только в форме шаблона: от пользователя приложения, с
    # прод-настройками, против подготовленного релиза.
    local tpl='sudo -u <APP_USER> env DJANGO_SETTINGS_MODULE=cargo\.settings <BASE>/releases/<sha>/\.venv/bin/python <BASE>/releases/<sha>/manage\.py '
    if grep -E '/manage\.py' "$f" | grep -Ev "$tpl" | grep -q .; then
        fail "в TEMPLATE.txt есть manage.py не по шаблону: $(grep -E '/manage\.py' "$f" | grep -Ev "$tpl" | head -n 1)"
    fi
    return 0
}

t_files_setup_has_sections() {
    local f title i key value name
    f=$(_tf_path deploy/SETUP.txt)
    _tf_no_cr "$f"
    # Заголовки разделов 1–10 — в порядке номеров.
    local titles=(
        'Факты прода'
        'Переход на автовыкат'
        'Настройки GitHub'
        'Как выкатывать'
        'Задержанный релиз'
        'Аварийный запуск без GitHub'
        'Ручное восстановление'
        'Восстановление из дампа'
        'Обёртка'
        'Примечания'
    )
    local prev=0 line
    for i in "${!titles[@]}"; do
        title=${titles[$i]}
        line=$(grep -nE "^== $((i + 1))\. $title" "$f" | head -n 1 | cut -d: -f1)
        [[ -n $line ]] || fail "в SETUP.txt нет заголовка «== $((i + 1)). $title»"
        ((line > prev)) || fail "заголовок «$((i + 1)). $title» не по порядку"
        prev=$line
    done
    # Шаги перехода 1–11 спеки — по порядку.
    prev=0
    for i in $(seq 1 11); do
        line=$(grep -nE "^--- Шаг $i\. " "$f" | head -n 1 | cut -d: -f1)
        [[ -n $line ]] || fail "в SETUP.txt нет «--- Шаг $i. …»"
        ((line > prev)) || fail "шаг перехода $i не по порядку"
        prev=$line
    done
    # Раздел ручного релиза (содержимое — t_files_setup_manual_release_section).
    assert_grep "$f" '^== 5а\. Ручной релиз'
    # Ключевые строки перехода.
    local needles=(
        'ExecStartPre=/usr/bin/test ! -e <BASE>/state/maintenance'
        'KillMode=mixed'
        'TimeoutStopSec=2400'
        'loginctl enable-linger <APP_USER>'
        '@reboot /usr/local/bin/cargointer-deploy --boot-check'
        'install -m 755 deploy/cargointer-deploy /usr/local/bin/'
        '/etc/cargointer-deploy.conf'
        '/etc/logrotate.d/cargointer-deploy'
        'cargointer-deploy --bootstrap <SHA>'
        'visudo -cf'
        'sudo -n -l'
        'restrict,command="/usr/local/bin/cargointer-deploy" ssh-ed25519'
        'systemctl disable --now gunicorn'
        'DEPLOY_NOTIFY_CHAT_ID'
        'DEPLOY_ENABLED'
        'sudo -iu <APP_USER> cargointer-deploy <sha> <mode>'
        'pg_restore --clean --if-exists'
        'state/inprogress'
        'state/prepared'
        'state/maintenance'
        'mode=rollback'
        'mode=abort'
        'migration_approvals.txt'
        'makemigrations'
        'sudo crontab -l'
        'sudo crontab -u www-data -l'
        'sudo systemctl kill -s SIGKILL gunicorn'
        '$ sudo -k'
        "sudo sed -i 's/^User=www-data\$/User=cargouser/' /etc/systemd/system/cargointer.service"
        '$ chmod 750 <BASE>/shared/logs'
        'sudo chgrp www-data <OLD_DIR>/.env && sudo chmod 640 <OLD_DIR>/.env'
        'ps -o user:16=,args='
    )
    for name in "${needles[@]}"; do
        grep -qF -- "$name" "$f" || fail "в SETUP.txt нет «$name»"
    done
    # Лишний gunicorn.service гасится SIGKILL ДО штатной остановки: по TERM он удалил бы путь
    # живого сокета cargointer.
    local kill_line stop_line
    kill_line=$(grep -nF -- 'sudo systemctl kill -s SIGKILL gunicorn' "$f" | head -n 1 | cut -d: -f1)
    stop_line=$(grep -nE -- '^[[:space:]]*sudo systemctl disable --now gunicorn$' "$f" | head -n 1 | cut -d: -f1)
    [[ -n $kill_line && -n $stop_line ]] || fail 'в SETUP.txt нет kill/disable gunicorn'
    (( kill_line < stop_line )) || fail 'SIGKILL gunicorn должен идти до disable --now gunicorn'
    # Проверки sudo — после сброса кэша пароля; отрицательная проверка не через sudo -n -l <cmd>
    # и не запуском блокирующего restart qcluster.
    local k_line l_line
    k_line=$(grep -nxF -- '  $ sudo -k' "$f" | head -n 1 | cut -d: -f1)
    l_line=$(grep -nF -- "sudo -n -l | grep -oE 'NOPASSWD" "$f" | head -n 1 | cut -d: -f1)
    [[ -n $k_line && -n $l_line ]] || fail 'в SETUP.txt нет sudo -k / sudo -n -l'
    (( k_line < l_line )) || fail 'sudo -k должен идти до sudo -n -l'
    assert_no_grep "$f" 'sudo -n /usr/bin/systemctl restart cargointer-qcluster'
    assert_no_grep "$f" 'sudo -n -l /usr/bin/systemctl'
    # Откат перехода: media не возвращается к www-data (веб и в откате от <APP_USER>).
    assert_no_grep "$f" 'chown -R www-data:www-data /var/www/cargointer/media'
    # Юниты пишутся через sed-подстановку меток (три юнита).
    local n_sed
    n_sed=$(grep -cF -- "sed \"s|<BASE>|/srv/cargointer|g; s|<APP_USER>|cargouser|g\" <<'EOF' | sudo tee /etc/systemd/system/cargointer" "$f")
    assert_eq 3 "$n_sed" 'юниты через sed-подстановку'
    # Старые EnvironmentFile и Environment=DJANGO_ALLOWED_HOSTS в новых юнитах не остаются:
    # SETUP.txt говорит их убрать, но сами строки в юнитах не пишет.
    assert_no_grep "$f" '^(EnvironmentFile|Environment=DJANGO_ALLOWED_HOSTS)'
    # qcluster и бот: venv раскрывается при старте (старый qcluster после переключения current
    # не импортирует из нового venv), exec оставляет главным процессом python.
    local cmd
    for cmd in qcluster run_bot; do
        # shellcheck disable=SC2016  # ищется буквальная строка юнита с $(...)
        grep -qxF -- 'ExecStart=/bin/bash -c '\''exec "$(readlink -f <BASE>/current/.venv)/bin/python" manage.py '"$cmd"\' "$f" ||
            fail "в SETUP.txt нет ExecStart с readlink -f и exec для manage.py $cmd"
    done
    assert_no_grep "$f" '^ExecStart=<BASE>/current/\.venv/bin/python'
    # Таблица «Факты прода»: каждый обязательный факт — со значением из facts.txt.
    local got
    for key in BASE APP_USER OLD_DIR HOST PYTHON_BIN PG_MAJOR PG_AUTH MEMORY_HIGH SHARED_LINKS \
        GUNICORN_BIND NGINX_LISTEN_LOOPBACK SYSTEMD_VERSION MEMORY_DELEGATED CRON_ENTRIES; do
        value=$(_tf_fact "$key")
        [[ -n $value ]] || fail "в facts.txt нет $key"
        got=$(awk -F'|' -v k="$key" '
            { a = $1; gsub(/^[ \t]+|[ \t]+$/, "", a)
              if (NF >= 2 && a == k) { b = $2; gsub(/^[ \t]+|[ \t]+$/, "", b); print b; exit } }' "$f")
        assert_eq "$value" "$got" "таблица фактов SETUP.txt: $key"
    done
    # Секреты и переменные, которые читает ci.yml, названы в SETUP.txt.
    while IFS= read -r name; do
        grep -qF -- "$name" "$f" || fail "в SETUP.txt нет секрета/переменной $name из ci.yml"
    done < <(grep -oE '(secrets|vars)\.[A-Z_]+' "$REPO_ROOT/.github/workflows/ci.yml" | cut -d. -f2 | sort -u)
    # Обязательные проверки защиты main — имена задач ci.yml.
    for name in validate tests migrations lint deploy-test; do
        grep -qE "^  $name:" "$REPO_ROOT/.github/workflows/ci.yml" || fail "в ci.yml нет задачи $name"
        grep -qF "{\"context\": \"$name\"}" "$f" || fail "в защите main (SETUP.txt) нет проверки $name"
    done
    # Разделы, на которые ссылаются сообщения выката, существуют.
    while IFS= read -r name; do
        grep -qE "^== [0-9]+а?\. $name" "$f" || fail "сообщения выката ссылаются на раздел «$name», его нет в SETUP.txt"
    done < <(grep -rhoE 'SETUP\.txt, (раздел )?«[^»]+»' "$REPO_ROOT/deploy/deploy.sh" "$REPO_ROOT/deploy/lib" |
        sed -E 's/.*«([^»]+)»/\1/' | sort -u)
    return 0
}

# Раздел 5а «Ручной релиз» (Задача 20): заглушки очереди 1б нет; порядок prepare → finish,
# abort, окно остановки (state/maintenance), барьер отката и восстановление из дампа — в самом
# разделе, а не где-то в файле.
t_files_setup_manual_release_section() {
    local f sec name a b
    f=$(_tf_path deploy/SETUP.txt)
    _tf_no_cr "$f"
    # Текст раздела 5а — от его заголовка до следующего «== ».
    sec=$T/setup-5a
    awk '/^== 5а\. /{ on = 1; print; next } on && /^== /{ exit } on' "$f" >"$sec"
    [[ -s $sec ]] || fail 'в SETUP.txt нет раздела «== 5а. Ручной релиз»'
    assert_grep "$sec" '^== 5а\. Ручной релиз'
    if grep -qF 'очередь 1б' "$f"; then
        fail "в SETUP.txt осталась заглушка «очередь 1б»: $(grep -m 1 -F 'очередь 1б' "$f")"
    fi
    local needles=(
        'mode=prepare'
        'mode=finish'
        'mode=abort'
        'mode=auto'
        'state/maintenance'
        'state/prepared'
        'state/barriers'
        'deploy/manual/<APP_VERSION>.txt'
        'TEMPLATE.txt'
        'Между prepare и finish'
        'После finish'
        '<BASE>/releases/<sha>/manage.py'
        'result=6 prepared'
        'result=0 finished'
        'result=5 held'
        'ExecStartPre'
        '--boot-check'
        'Восстановление из дампа'
        'Ручное восстановление'
    )
    for name in "${needles[@]}"; do
        grep -qF -- "$name" "$sec" || fail "в разделе 5а SETUP.txt нет «$name»"
    done
    # prepare и finish запускаются с явным SHA подготовленного релиза (пусто — голова main, а
    # finish с другим SHA отказывает); prepare — раньше finish.
    a=$(grep -nF -- 'gh workflow run ci.yml --ref main -f sha=<sha> -f mode=prepare' "$sec" | head -n 1 | cut -d: -f1)
    b=$(grep -nF -- 'gh workflow run ci.yml --ref main -f sha=<sha> -f mode=finish' "$sec" | head -n 1 | cut -d: -f1)
    [[ -n $a ]] || fail 'в разделе 5а нет запуска prepare с явным sha'
    [[ -n $b ]] || fail 'в разделе 5а нет запуска finish с явным sha'
    ((a < b)) || fail 'в разделе 5а finish описан раньше prepare'
    grep -qF -- 'gh workflow run ci.yml --ref main -f mode=abort' "$sec" || fail 'в разделе 5а нет запуска abort'
    # Команды manage.py ручных шагов — только по шаблону TEMPLATE.txt (прод-настройки, релиз <sha>).
    local tpl='env DJANGO_SETTINGS_MODULE=cargo\.settings <BASE>/releases/<sha>/\.venv/bin/python <BASE>/releases/<sha>/manage\.py '
    if grep -E 'releases/<sha>/manage\.py' "$sec" | grep -Ev "$tpl" | grep -q .; then
        fail "в разделе 5а manage.py не по шаблону: $(grep -E 'releases/<sha>/manage\.py' "$sec" | grep -Ev "$tpl" | head -n 1)"
    fi
    return 0
}

t_files_conf_example_keys() {
    local f key keys line value
    f=$(_tf_path deploy/cargointer-deploy.conf.example)
    _tf_no_cr "$f"
    # Значимые строки — только KEY=VALUE (файл читается grep, не исполняется), без кавычек.
    while IFS= read -r line; do
        [[ $line =~ ^[A-Z][A-Z0-9_]*=[^[:space:]] ]] || fail "в примере конфига не KEY=VALUE: «$line»"
        [[ $line != *\"* && $line != *\'* ]] || fail "в примере конфига кавычки (conf_get их не снимает): «$line»"
    done < <(_tf_meaningful "$f")
    # Все ключи таблицы конфига плана.
    keys=(BASE STATIC_LINK PYTHON_BIN SHARED_LINKS MEMORY_HIGH WRAPPER POLL_INTERVAL LOCK_WAIT_SECONDS
        HEALTH_TIMEOUT HEALTH_SETTLE BOOT_RETRY_COUNT BOOT_RETRY_SLEEP QCHECK_DELAY KEEP_RELEASES
        MIN_FREE_KB_BUILD MIN_FREE_KB_BACKUP DUMP_KEEP DUMP_MAX_AGE_DAYS)
    for key in "${keys[@]}"; do
        grep -qE "^$key=" "$f" || fail "в примере конфига нет ключа $key"
    done
    # И все ключи, которые читает код (кроме PROC_UPTIME — только для стенда).
    while IFS= read -r key; do
        [[ $key == PROC_UPTIME ]] && continue
        grep -qE "^$key=" "$f" || fail "код читает $key, в примере конфига его нет"
    done < <(grep -ohE 'conf_(get|num) [A-Z][A-Z_]+' "$REPO_ROOT/deploy/cargointer-deploy" \
        "$REPO_ROOT/deploy/deploy.sh" "$REPO_ROOT"/deploy/lib/*.sh | awk '$2 != "KEY" { print $2 }' | sort -u)
    # Значения прода — из facts.txt.
    for key in BASE STATIC_LINK PYTHON_BIN SHARED_LINKS MEMORY_HIGH; do
        value=$(grep -E "^$key=" "$f" | tail -n 1)
        assert_eq "$key=$(_tf_fact "$key")" "$value" "значение прода в примере конфига"
    done
    return 0
}

# ci.yml, задача deploy, шаг «Выкат по SSH» (спека autofix 5.7): скрипт шага выполняется как в
# Actions (bash -eo pipefail) с поддельным ssh; проверяются цвет (выход шага) и текст summary.
_tf_ci_deploy_script() {
    awk '
        /^      - name: Выкат по SSH$/ { f = 1; next }
        f && /^        run: \|$/ { r = 1; next }
        r { if ($0 != "" && substr($0, 1, 10) != "          ") exit; print substr($0, 11) }
    ' "$REPO_ROOT/.github/workflows/ci.yml"
}

# _tf_ci_run RC LINES — выполнить шаг: ssh печатает LINES и выходит с RC. Выход шага — код
# функции; stdout шага — $T/ci.out, summary — $T/ci.summary.
_tf_ci_run() {
    local rc=0
    rm -rf "$T/ci"
    mkdir -p "$T/ci/bin" "$T/ci/tmp" || fail 'mkdir ci'
    cat >"$T/ci/bin/ssh" <<'EOF'
#!/usr/bin/env bash
printf %s "$CI_FAKE_LINES"
exit "$CI_FAKE_RC"
EOF
    chmod +x "$T/ci/bin/ssh"
    : >"$T/ci.summary"
    PATH="$T/ci/bin:$PATH" CI_FAKE_RC=$1 CI_FAKE_LINES=$2 SHA=0123456789abcdef0123456789abcdef01234567 \
        MODE=auto DEPLOY_HOST=h DEPLOY_PORT=22 DEPLOY_USER=u RUNNER_TEMP="$T/ci/tmp" \
        GITHUB_STEP_SUMMARY="$T/ci.summary" bash --noprofile --norc -eo pipefail "$T/ci-step.sh" \
        >"$T/ci.out" 2>&1 || rc=$?
    return "$rc"
}

t_files_ci_deploy_deferred_verdicts() {
    _tf_ci_deploy_script >"$T/ci-step.sh"
    grep -q 'ssh -i' "$T/ci-step.sh" || fail "в ci.yml не найден скрипт шага «Выкат по SSH»: $(_short "$T/ci-step.sh")"
    _tf_no_cr "$REPO_ROOT/.github/workflows/ci.yml"
    local w
    for w in arrival-busy superseded deferred-expired; do
        grep -qE "^ +$w\) text=" "$T/ci-step.sh" || fail "в ci.yml нет ветки $w"
    done
    # (2, arrival-busy) — зелёный, «отложен на сервере», без ::error.
    _tf_ci_run 2 $'step=fetch ok\nstep=hold skip\nresult=2 arrival-busy\n'
    assert_code 0 "2 arrival-busy — зелёный; вывод: $(_short "$T/ci.out")"
    assert_grep "$T/ci.summary" '\*\*Итог: зелёный\*\* — код 2, result: .arrival-busy.: отложен на сервере'
    assert_no_grep "$T/ci.out" '::error::'
    # Прочие 2 — по-прежнему красные.
    _tf_ci_run 2 $'result=2 refused\n'
    assert_code 1 "2 refused — красный"
    assert_grep "$T/ci.summary" '\*\*Итог: красный\*\*'
    # (0, superseded) — зелёный.
    _tf_ci_run 0 $'step=fetch skip\nresult=0 superseded\n'
    assert_code 0 "0 superseded — зелёный"
    assert_grep "$T/ci.summary" 'зелёный.*result: .superseded.: более новый коммит выкатит свой запуск'
    # (3, deferred-expired) — красный, текст спеки.
    _tf_ci_run 3 $'step=hold skip\nresult=3 deferred-expired\n'
    assert_code 1 "3 deferred-expired — красный"
    assert_grep "$T/ci.out" '^::error::выкат: код 3 — отложенный выкат не дождался окончания прихода — не выкачено, сайт не тронут; Run workflow auto позже$'
    return 0
}
