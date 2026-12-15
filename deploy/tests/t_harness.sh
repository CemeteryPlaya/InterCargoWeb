#!/usr/bin/env bash
# Самопроверки bash-стенда выката (фикстуры и стабы). Раннер: deploy/tests/test_deploy.sh harness
# Функции t_* вызываются раннером в готовом мире (world_new): $T, $BASE, $STUB_DIR, PATH со стабами.

t_harness_world() {
    local c0 s1 s2 m tip u
    assert_eq true "$(git -C "$BASE/repo.git" rev-parse --is-bare-repository)" "repo.git — bare"
    assert_eq '+refs/heads/main:refs/remotes/origin/main' \
        "$(git -C "$BASE/repo.git" config --get remote.origin.fetch)" "refspec repo.git"
    for d in releases venvs shared/logs backups state; do
        [[ -d $BASE/$d ]] || fail "нет каталога $BASE/$d"
    done
    assert_eq 700 "$(stat -c %a "$BASE/state")" "права state/"
    assert_eq 600 "$(stat -c %a "$BASE/shared/.env")" "права shared/.env"
    assert_file "$BASE/shared/bot.log"
    assert_grep "$BASE/shared/.env" '^TELEGRAM_BOT_TOKEN=tg-secret-123$'
    assert_grep "$BASE/shared/.env" '^DB_PASSWORD=pg-pass-456$'
    assert_grep "$CARGOINTER_DEPLOY_CONF" "^BASE=$BASE\$"
    assert_grep "$CARGOINTER_DEPLOY_CONF" '^POLL_INTERVAL=0\.2$'
    assert_eq "$T/bin/python3" "$(conf_value PYTHON_BIN)"
    [[ -x $T/bin/sudo && -x $T/bin/venv-python ]] || fail "стабы не исполняемые"
    assert_eq "$T/bin/sudo" "$(command -v sudo)" "стабы первыми в PATH"

    # Базовый коммит поддерживаемый; идентичность git — от стенда.
    c0=$(commit_c0)
    for f in myprofile/migrations/0001_initial.py constraints.txt requirements.txt manage.py \
        deploy/migration_approvals.txt locale/ru/LC_MESSAGES/django.po .gitignore; do
        git -C "$T/work" cat-file -e "$c0:$f" || fail "в c0 нет $f"
    done
    if [[ -f $REPO_ROOT/deploy/deploy.sh ]]; then
        git -C "$T/work" cat-file -e "$c0:deploy/deploy.sh" || fail "в c0 нет deploy/deploy.sh"
    fi
    git -C "$T/work" show "$c0:cargo/settings.py" >"$T/settings.py"
    assert_grep "$T/settings.py" "^APP_VERSION = '9\.9\.0'$"
    git -C "$T/work" show "$c0:.gitignore" >"$T/gi"
    assert_grep "$T/gi" '^/\.venv$'
    assert_no_grep "$T/gi" '^migrations/'
    assert_eq 't <t@t>' "$(git -C "$T/work" log -1 --format='%an <%ae>' "$c0")" "автор коммита фикстуры"
    if git -C "$T/work" ls-tree -r --name-only "$c0" | grep -q __pycache__; then
        fail "в c0 попал __pycache__"
    fi

    # repo.git после fetch видит голову origin.
    s1=$(commit "второй" docs/a.txt=hello)
    _q git -C "$BASE/repo.git" fetch
    assert_eq "$(git -C "$T/origin.git" rev-parse refs/heads/main)" \
        "$(git -C "$BASE/repo.git" rev-parse refs/remotes/origin/main)" "origin/main в repo.git"
    assert_eq "$s1" "$(git -C "$BASE/repo.git" rev-parse refs/remotes/origin/main)"

    # commit: удаление, содержимое с «=» и переводами строк.
    s2=$(commit "третий" docs/a.txt=@del "docs/b.txt=x=1"$'\n'"y")
    git -C "$T/work" cat-file -e "$s2:docs/a.txt" 2>/dev/null && fail "docs/a.txt не удалён"
    assert_eq $'x=1\ny' "$(git -C "$T/work" show "$s2:docs/b.txt")"

    # commit_unsupported: без deploy.sh; следующий коммит его возвращает.
    : >"$T/work/deploy/deploy.sh"
    s2=$(commit "c deploy.sh")
    u=$(commit_unsupported)
    git -C "$T/work" cat-file -e "$u:deploy/deploy.sh" 2>/dev/null && fail "в unsupported есть deploy.sh"
    s2=$(commit "после unsupported")
    git -C "$T/work" cat-file -e "$s2:deploy/deploy.sh" || fail "deploy.sh не вернулся"

    # merge_branch: промежуточный коммит ветки — не first-parent.
    m=$(merge_branch "Merge PR" commit "в ветке" docs/c.txt=1)
    tip=$(branch_tip)
    git -C "$T/work" merge-base --is-ancestor "$tip" "$m" || fail "ветка не влита"
    if git -C "$T/work" rev-list --first-parent "$m" | grep -qx "$tip"; then
        fail "коммит ветки оказался first-parent"
    fi
    assert_eq "$m" "$(git -C "$T/origin.git" rev-parse refs/heads/main)" "merge в origin/main"

    # commit_side: только в другой ветке origin.
    s1=$(commit_side other "сбоку" docs/d.txt=1)
    git -C "$T/origin.git" merge-base --is-ancestor "$s1" refs/heads/main && fail "commit_side попал в main"
    assert_eq main "$(git -C "$T/work" symbolic-ref --short HEAD)"

    # use_fake_executor: deploy.sh = fake-executor.sh и уникальная метка.
    use_fake_executor
    s1=$(commit "fake 1")
    s2=$(commit "fake 2")
    git -C "$T/work" show "$s1:deploy/deploy.sh" | cmp -s - "$TESTS_DIR/fake-executor.sh" ||
        fail "deploy.sh не fake-executor"
    [[ $(fake_id_of "$s1") != "$(fake_id_of "$s2")" ]] || fail "метки fake-id совпали"
    return 0
}

t_harness_sudo_denies_blocking_qcluster_restart() {
    local t0 t1
    sudo -n /usr/bin/systemctl restart cargointer-qcluster 2>/dev/null
    assert_code 1 "блокирующий restart qcluster"
    assert_grep "$STUB_DIR/calls.log" '^DENIED sudo -n /usr/bin/systemctl restart cargointer-qcluster$'
    sudo /usr/bin/systemctl restart cargointer 2>/dev/null
    assert_code 1 "без -n"
    sudo -n systemctl restart cargointer 2>/dev/null
    assert_code 1 "не абсолютный путь"
    sudo -n /usr/bin/systemctl start cargointer 2>/dev/null
    assert_code 1 "start не разрешён"
    systemctl restart cargointer 2>/dev/null
    assert_code 1 "systemctl restart без sudo"
    assert_grep "$STUB_DIR/calls.log" '^DENIED systemctl restart cargointer$'

    t0=$(systemctl show -p ActiveEnterTimestampMonotonic --value cargointer-qcluster)
    assert_eq 1000000 "$t0" "ActiveEnterTimestampMonotonic по умолчанию"
    sudo -n /usr/bin/systemctl restart --no-block cargointer-qcluster
    assert_code 0 "restart --no-block qcluster"
    t1=$(systemctl show -p ActiveEnterTimestampMonotonic --value cargointer-qcluster)
    ((t1 > t0)) || fail "ActiveEnterTimestampMonotonic не обновился: $t0 → $t1"
    assert_eq 0 "$(systemctl show -p NRestarts --value cargointer-qcluster)" "NRestarts"
    assert_eq $'NRestarts=0\nActiveState=active' "$(systemctl show -p NRestarts -p ActiveState cargointer-qcluster)"

    sudo -n /usr/bin/systemctl restart cargointer
    assert_code 0
    sudo -n /usr/bin/systemctl restart cargointer-bot
    assert_code 0
    sudo -n /usr/bin/systemctl stop cargointer-bot
    assert_code 0
    assert_eq inactive "$(systemctl is-active cargointer-bot)"
    systemctl is-active --quiet cargointer-bot
    assert_code 3 "is-active неактивного"
    assert_eq $'active\ninactive' "$(systemctl is-active cargointer cargointer-bot)"

    # Окно остановки: restart при state/maintenance оставляет юнит failed.
    : >"$BASE/state/maintenance"
    sudo -n /usr/bin/systemctl restart cargointer 2>/dev/null
    assert_code 1 "restart при maintenance"
    assert_eq failed "$(systemctl is-active cargointer)"
    sudo -n /usr/bin/systemctl restart --no-block cargointer-qcluster
    assert_code 0 "--no-block при maintenance"
    assert_eq failed "$(systemctl is-active cargointer-qcluster)"
    assert_grep "$STUB_DIR/sudo.log" '^maintenance=yes -n /usr/bin/systemctl restart cargointer$'
    rm -f "$BASE/state/maintenance"
    sudo -n /usr/bin/systemctl restart cargointer
    assert_eq active "$(systemctl is-active cargointer)"

    # Крючок убийства: SIGKILL pid из inprogress на втором совпадении.
    local pid
    sleep 30 &
    pid=$!
    printf 'pid=%s\nstep=restart\n' "$pid" >"$BASE/state/inprogress"
    STUB_SUDO_KILL_ON='restart cargointer$' STUB_SUDO_KILL_NTH=2 sudo -n /usr/bin/systemctl restart cargointer-bot
    STUB_SUDO_KILL_ON='restart cargointer$' STUB_SUDO_KILL_NTH=2 sudo -n /usr/bin/systemctl restart cargointer
    pid_alive "$pid" || fail "убит на первом совпадении"
    STUB_SUDO_KILL_ON='restart cargointer$' STUB_SUDO_KILL_NTH=2 sudo -n /usr/bin/systemctl restart cargointer
    assert_code 0 "стаб доделал команду после убийства"
    wait_until 5 pid_dead "$pid" || fail "не убит на втором совпадении"
    assert_grep "$STUB_DIR/calls.log" "^SIGNAL KILL pid=$pid \\(sudo -n /usr/bin/systemctl restart cargointer\\)\$"
    assert_eq 1 "$(calls_count '^SIGNAL ')" "сигнал ровно один"
    return 0
}

t_harness_systemd_run_runs_execstoppost() {
    local u=cargointer-deploy-t1 pid
    XDG_RUNTIME_DIR="/run/user/$(id -u)"
    export XDG_RUNTIME_DIR
    cat >"$T/main.sh" <<EOF
env >"$T/main.env"
echo "stdout main"
echo "stderr main" >&2
sleep 0.5
EOF
    cat >"$T/post.sh" <<EOF
printf 'result=%s status=%s\n' "\$SERVICE_RESULT" "\$EXIT_STATUS" >>"$T/post.done"
EOF
    LEAK_ME=1 XDG_RUNTIME_DIR=/run/user/4242 systemd-run --user --collect --unit="$u" \
        -p Nice=10 -p KillMode=mixed -p ExecStopPost="/bin/bash $T/post.sh" \
        --setenv=FOO=bar /bin/bash "$T/main.sh" >"$T/sr.out" 2>"$T/sr.err"
    assert_code 0 "systemd-run"
    assert_eq '' "$(cat "$T/sr.out")" "stdout systemd-run"
    assert_eq active "$(systemctl --user is-active "$u")" "юнит активен во время работы"
    wait_until 10 test -s "$T/post.done" || fail "ExecStopPost не выполнен"
    wait_until 5 unit_is "$u" inactive || fail "юнит не стал inactive: $(unit_state "$u")"
    systemctl --user is-active "$u" >/dev/null
    assert_code 3 "is-active завершённого юнита"
    assert_grep "$T/post.done" '^result=success status=0$'
    assert_grep "$STUB_DIR/calls.log" "^systemd-run XDG_RUNTIME_DIR=/run/user/4242 --user --collect --unit=$u "
    assert_grep "$STUB_DIR/units/$u.props" '^KillMode=mixed$'
    assert_grep "$STUB_DIR/units/$u.props" "^ExecStopPost=/bin/bash $T/post.sh\$"
    # Чистое окружение: только PATH/HOME/CARGOINTER_DEPLOY_CONF/STUB_DIR/STUB_* и --setenv.
    assert_grep "$T/main.env" '^FOO=bar$'
    assert_grep "$T/main.env" "^STUB_DIR=$STUB_DIR\$"
    assert_grep "$T/main.env" "^CARGOINTER_DEPLOY_CONF=$CARGOINTER_DEPLOY_CONF\$"
    assert_no_grep "$T/main.env" '^LEAK_ME='
    assert_no_grep "$T/main.env" '^GIT_AUTHOR_NAME='
    # Как у пользовательского менеджера systemd: XDG_RUNTIME_DIR юнита — /run/user/<uid>.
    assert_grep "$T/main.env" "^XDG_RUNTIME_DIR=/run/user/$(id -u)\$"
    assert_grep "$STUB_DIR/units/$u.log" '^stdout main$'

    # Убитый главный процесс: ExecStopPost всё равно выполняется.
    : >"$T/post.done"
    printf 'sleep 30\n' >"$T/main.sh"
    systemd-run --user --collect --unit=cargointer-deploy-t2 -p ExecStopPost="/bin/bash $T/post.sh" \
        /bin/bash "$T/main.sh" 2>/dev/null
    wait_until 5 test -s "$STUB_DIR/units/cargointer-deploy-t2.pid" || fail "нет pid юнита"
    pid=$(<"$STUB_DIR/units/cargointer-deploy-t2.pid")
    kill -9 "$pid"
    wait_until 10 test -s "$T/post.done" || fail "ExecStopPost после SIGKILL не выполнен"
    assert_grep "$T/post.done" '^result=signal status=KILL$'

    # Таймер: только запись; STUB_RUN_TIMERS=1 — выполнить сразу.
    systemd-run --user --collect --on-active=55m --unit=cargointer-qcheck-x /bin/bash -c "touch $T/timer.ran" 2>/dev/null
    assert_code 0
    assert_file "$STUB_DIR/units/cargointer-qcheck-x.timer"
    assert_no_file "$T/timer.ran"
    STUB_RUN_TIMERS=1 systemd-run --user --on-active=55m --unit=cargointer-qcheck-y /bin/bash -c "touch $T/timer.ran" 2>/dev/null
    assert_file "$T/timer.ran"

    STUB_SYSTEMD_RUN_FAIL=1 systemd-run --user --unit=x /bin/true 2>/dev/null
    assert_code 1 "сбой запуска"

    # fake-executor под systemd-run: STUB_* доходят через чистое окружение, inprogress,
    # status.<runid>, уборка run/<runid>; занятая блокировка → result=2 busy.
    local runid=20261215000000-abcdef st="$BASE/state" sha
    sha=$(printf 'a%.0s' {1..40})
    mkdir -p "$st/run/$runid/deploy"
    cp "$TESTS_DIR/fake-executor.sh" "$st/run/$runid/deploy/deploy.sh"
    printf 'fake-7\n' >"$st/run/$runid/deploy/fake-id"
    printf 'sha=%s\nmode=auto\nexecutor_sha=%s\n' "$sha" "$sha" >"$st/run/$runid/args"
    STUB_FAKE_STEPS='step=fetch ok;мусор;step=build ok' STUB_FAKE_RESULT=3 STUB_FAKE_SLEEP=1 \
        systemd-run --user --collect --unit="cargointer-deploy-$runid" \
        /bin/bash "$st/run/$runid/deploy/deploy.sh" "$runid" "$sha" auto 2>/dev/null
    wait_until 5 grep -q '^step=build$' "$st/inprogress" || fail "inprogress.step не build: $(_short "$st/inprogress")"
    assert_grep "$st/inprogress" '^fake_id=fake-7$'
    assert_grep "$st/inprogress" "^executor_sha=$sha\$"
    wait_until 10 unit_is "cargointer-deploy-$runid" inactive || fail "fake-executor не завершился"
    assert_eq $'step=fetch ok\nмусор\nstep=build ok\nresult=3 not-deployed' "$(cat "$st/status.$runid")"
    assert_no_file "$st/inprogress"
    assert_no_file "$st/run/$runid"
    assert_grep "$STUB_DIR/calls.log" "^fake-executor id=fake-7 runid=$runid sha=$sha mode=auto\$"

    exec 7>"$st/lock"
    flock -n 7 || fail "не удалось взять блокировку"
    bash "$TESTS_DIR/fake-executor.sh" r2 "$sha" rollback
    assert_code 2 "fake-executor при занятой блокировке"
    exec 7>&-
    assert_eq 'result=2 busy' "$(cat "$st/status.r2")"
    return 0
}

t_harness_curl_records_argv_without_token() {
    local rel
    printf 'Выкат ✅\nстрока "2"\n' >"$T/msg"
    curl --max-time 10 -sS --config - <<EOF
url = "https://api.telegram.org/bottg-secret-123/sendMessage"
data-urlencode = "chat_id=42"
data-urlencode = "text@$T/msg"
EOF
    assert_code 0 "отправка в Telegram"
    assert_no_grep "$STUB_DIR/calls.log" 'tg-secret-123'
    assert_grep "$STUB_DIR/calls.log" '^curl --max-time 10 -sS --config -$'
    assert_eq 1 "$(tg_count)"
    cmp -s "$T/msg" "$STUB_DIR/tg/1.txt" || fail "текст сообщения искажён: $(cat "$STUB_DIR/tg/1.txt")"
    assert_grep "$STUB_DIR/tg/1.meta" '^chat_id=42$'
    assert_grep "$STUB_DIR/tg/1.meta" '^token_matches_env=yes$'
    assert_no_grep "$STUB_DIR/tg/1.meta" 'tg-secret-123'

    printf 'url = "https://api.telegram.org/botX/sendMessage"\ndata-urlencode = "text=hi"\n' |
        STUB_TG_FAIL=1 curl -sS --config - 2>/dev/null
    assert_code 7 "STUB_TG_FAIL"
    assert_eq 1 "$(tg_count)" "неудачная отправка не доставлена"

    # /healthz/ и статика через --resolve.
    rel="$BASE/releases/abc1234"
    mkdir -p "$rel/cargo" "$rel/static/admin/css"
    printf 'abc1234\n' >"$rel/REVISION"
    printf "APP_VERSION = '9.9.0'\n" >"$rel/cargo/settings.py"
    printf 'body{}\n' >"$rel/static/admin/css/base.css"
    chmod 755 "$rel" "$rel/static" "$rel/static/admin" "$rel/static/admin/css"
    chmod 644 "$rel/static/admin/css/base.css"
    ln -s releases/abc1234 "$BASE/current"
    ln -s "$rel/static" "$STATIC_LINK"

    curl -sS --max-time 5 https://cargointer.kz/healthz/ 2>/dev/null
    assert_code 6 "без --resolve хост не разрешается"
    assert_eq '{"status": "ok", "version": "9.9.0", "revision": "abc1234"}' \
        "$(curl -sS --resolve cargointer.kz:443:127.0.0.1 https://cargointer.kz/healthz/)"
    assert_eq 200 "$(curl -s -o /dev/null -w '%{http_code}' --resolve cargointer.kz:443:127.0.0.1 \
        https://cargointer.kz/static/admin/css/base.css)" "статика 644/755"
    chmod 600 "$rel/static/admin/css/base.css"
    assert_eq 403 "$(curl -s -o /dev/null -w '%{http_code}' --resolve cargointer.kz:443:127.0.0.1 \
        https://cargointer.kz/static/admin/css/base.css)" "статика 600"
    chmod 644 "$rel/static/admin/css/base.css"
    chmod 700 "$rel/static/admin"
    assert_eq 403 "$(curl -s -o /dev/null -w '%{http_code}' --resolve cargointer.kz:443:127.0.0.1 \
        https://cargointer.kz/static/admin/css/base.css)" "каталог 700"
    STUB_HEALTH_DOWN=1 curl -fsS -o /dev/null --resolve cargointer.kz:443:127.0.0.1 https://cargointer.kz/healthz/ 2>/dev/null
    assert_code 22 "STUB_HEALTH_DOWN"
    printf 'def5678\n' >"$rel/REVISION"
    STUB_HEALTH_STALE=1 curl -sS -o "$T/h.json" --resolve cargointer.kz:443:127.0.0.1 https://cargointer.kz/healthz/
    assert_grep "$T/h.json" '"revision": "abc1234"'
    return 0
}

t_harness_df_posix() {
    local pid
    df -Pk "$BASE" >"$T/df"
    assert_code 0
    assert_eq 2 "$(wc -l <"$T/df")" "строк в выводе df"
    assert_grep "$T/df" '^Filesystem +1024-blocks +Used +Available +Capacity +Mounted on$'
    assert_eq 10485760 "$(awk 'NR == 2 { print $4 }' "$T/df")" "свободно по умолчанию"
    assert_eq 100 "$(STUB_DF_KB=100 df -Pk "$BASE" | awk 'NR == 2 { print $4 }')"
    stub_set STUB_DF_BACKUP_KB 10
    assert_eq 10 "$(df -Pk "$BASE/backups" | awk 'NR == 2 { print $4 }')" "backups/"
    assert_eq 10485760 "$(df -Pk "$BASE" | awk 'NR == 2 { print $4 }')" "BASE при STUB_DF_BACKUP_KB"
    assert_grep "$STUB_DIR/calls.log" "^df -Pk $BASE/backups\$"

    # Общий сигнальный крючок: первое совпадение, затем сон и обычная работа.
    sleep 30 &
    pid=$!
    printf 'pid=%s\nstep=build\n' "$pid" >"$BASE/state/inprogress"
    STUB_SIGNAL_ON='df:backups' STUB_SIGNAL=TERM df -Pk "$BASE" >/dev/null
    pid_alive "$pid" || fail "сигнал при несовпавшем ERE"
    STUB_SIGNAL_ON='df:backups' STUB_SIGNAL=TERM STUB_SIGNAL_SLEEP=0.2 df -Pk "$BASE/backups" >"$T/df2"
    assert_code 0 "стаб доработал после сигнала"
    assert_eq 2 "$(wc -l <"$T/df2")"
    wait_until 5 pid_dead "$pid" || fail "TERM не доставлен"
    assert_grep "$STUB_DIR/calls.log" "^SIGNAL TERM pid=$pid \\(df -Pk $BASE/backups\\)\$"
    sleep 30 &
    pid=$!
    printf 'pid=%s\n' "$pid" >"$BASE/state/inprogress"
    STUB_SIGNAL_ON='df:backups' STUB_SIGNAL=TERM df -Pk "$BASE/backups" >/dev/null
    pid_alive "$pid" || fail "крючок сработал второй раз"
    return 0
}

t_harness_migrate_plan_lists_release_files() {
    local py out
    commit_c0 >/dev/null
    commit "миграции" myprofile/migrations/0002_x.py='# m' other/migrations/__init__.py= \
        other/migrations/0001_initial.py='# o' >/dev/null
    "$T/bin/python3" -m venv "$T/venv"
    assert_code 0 "python3 -m venv"
    assert_eq 1 "$(<"$STUB_DIR/.count.venv")" "счётчик venv"
    py="$T/venv/bin/python"
    [[ -x $py && -x $T/venv/bin/pip ]] || fail "venv без python/pip"

    out=$(cd "$T/work" && DJANGO_SETTINGS_MODULE=cargo.settings "$py" manage.py migrate --plan)
    assert_eq $'Planned operations:\nmyprofile.0001_initial\n    Stub operation\nmyprofile.0002_x\n    Stub operation\nother.0001_initial\n    Stub operation' "$out"
    assert_grep "$STUB_DIR/calls.log" "^venv-python DSM=cargo.settings cwd=$T/work manage.py migrate --plan\$"

    printf 'myprofile.0001_initial\n' >"$STUB_DIR/applied"
    printf 'django_q.0099_x\n' >"$STUB_DIR/thirdparty"
    out=$(cd "$T/work" && "$py" manage.py migrate --plan | grep -E '^[a-z_]+\.[0-9]')
    assert_eq $'django_q.0099_x\nmyprofile.0002_x\nother.0001_initial' "$out" "план минус applied плюс thirdparty"
    assert_grep "$STUB_DIR/calls.log" "^venv-python DSM= cwd=$T/work "

    (cd "$T/work" && STUB_MIGRATE_FAIL_AFTER=1 "$py" manage.py migrate --noinput >/dev/null 2>&1)
    assert_code 1 "STUB_MIGRATE_FAIL_AFTER"
    assert_eq $'myprofile.0001_initial\ndjango_q.0099_x' "$(cat "$STUB_DIR/applied")"
    (cd "$T/work" && "$py" manage.py migrate --noinput >/dev/null)
    assert_code 0 "migrate"
    out=$(cd "$T/work" && "$py" manage.py migrate --plan)
    assert_eq $'Planned operations:\n  No planned migration operations.' "$out"

    # Серверная проверка: STUB-DESTRUCTIVE без отметки — ошибка, с отметкой — проходит.
    local b h
    b=$(git -C "$T/work" rev-parse HEAD)
    h=$(commit "удаление поля" myprofile/migrations/0003_rm.py='# STUB-DESTRUCTIVE')
    (cd "$T/work" && "$py" deploy/check_migrations.py --server --base "$b" --head "$h" 2>"$T/cm.err")
    assert_code 1 "неодобренная разрушающая"
    assert_grep "$T/cm.err" 'myprofile\.0003_rm destructive-ok'
    h=$(commit "одобрение" "deploy/migration_approvals.txt=$(cat "$T/work/deploy/migration_approvals.txt")
myprofile.0003_rm destructive-ok удаляем поле")
    (cd "$T/work" && "$py" deploy/check_migrations.py --server --base "$b" --head "$h")
    assert_code 0 "одобренная разрушающая"

    # Прочие подкоманды.
    (cd "$T/work" && STUB_PIP_FAIL=1 "$T/venv/bin/pip" install -r requirements.txt >/dev/null 2>&1)
    assert_code 1 "STUB_PIP_FAIL"
    (cd "$T/work" && STUB_CHECK_FAIL=1 "$py" manage.py check --deploy >/dev/null 2>&1)
    assert_code 1 "STUB_CHECK_FAIL"
    (cd "$T/work" && STATIC_ROOT="$T/st" "$py" manage.py collectstatic --noinput >/dev/null)
    assert_eq 600 "$(stat -c %a "$T/st/admin/css/base.css")" "collectstatic с umask 077"
    assert_eq 700 "$(stat -c %a "$T/st/admin")"
    printf 'yes\n' >"$STUB_DIR/shell.1"
    assert_eq yes "$("$py" manage.py shell -c 'print(1)')"
    assert_eq '' "$("$py" manage.py shell -c 'print(2)')"
    assert_eq 'print(2)' "$(cat "$STUB_DIR/shell.2.code")"
    return 0
}

t_harness_user_bus_requires_xdg_runtime_dir() {
    # world_new убирает переменные шины хоста — итог не зависит от окружения раннера.
    [[ -z ${XDG_RUNTIME_DIR-} ]] || fail "world_new не убрал XDG_RUNTIME_DIR: $XDG_RUNTIME_DIR"
    [[ -z ${DBUS_SESSION_BUS_ADDRESS-} ]] || fail "world_new не убрал DBUS_SESSION_BUS_ADDRESS"

    # Пусто → пользовательская шина недоступна (как настоящие systemd-run/systemctl --user).
    systemd-run --user --collect --unit=cargointer-deploy-nobus /bin/true 2>"$T/sr.err"
    assert_code 1 "systemd-run --user без XDG_RUNTIME_DIR"
    assert_grep "$T/sr.err" 'Failed to connect to bus'
    assert_no_file "$STUB_DIR/units/cargointer-deploy-nobus"
    systemctl --user is-active cargointer-deploy-nobus >/dev/null 2>"$T/sc.err"
    assert_code 1 "systemctl --user без XDG_RUNTIME_DIR"
    assert_grep "$T/sc.err" 'Failed to connect to bus'
    XDG_RUNTIME_DIR='' systemd-run --user --on-active=55m --unit=q /bin/true 2>/dev/null
    assert_code 1 "таймер без XDG_RUNTIME_DIR"
    # Системным юнитам шина пользователя не нужна.
    assert_eq active "$(systemctl is-active cargointer)"

    # Задан → работает.
    XDG_RUNTIME_DIR="/run/user/$(id -u)" systemd-run --user --collect --unit=cargointer-deploy-bus \
        /bin/true 2>/dev/null
    assert_code 0 "systemd-run --user с XDG_RUNTIME_DIR"
    wait_until 5 unit_is cargointer-deploy-bus inactive || fail "юнит не завершился"
    XDG_RUNTIME_DIR="/run/user/$(id -u)" systemctl --user is-active cargointer-deploy-bus >/dev/null
    assert_code 3 "systemctl --user с XDG_RUNTIME_DIR"
    return 0
}

t_harness_check_migrations_stub_cli() {
    local py b h
    commit_c0 >/dev/null
    b=$(git -C "$T/work" rev-parse HEAD)
    h=$(commit "миграция" myprofile/migrations/0002_x.py='# m')
    "$T/bin/python3" -m venv "$T/venv"
    py="$T/venv/bin/python"
    cd "$T/work" || fail "cd"

    # Как argparse/CheckError настоящего deploy/check_migrations.py: выход 2.
    "$py" deploy/check_migrations.py --server --base "$b" 2>"$T/e"
    assert_code 2 "нет --head"
    assert_grep "$T/e" 'нужны --base и --head'
    "$py" deploy/check_migrations.py --server --head "$h" 2>"$T/e"
    assert_code 2 "нет --base"
    assert_grep "$T/e" 'нужны --base и --head'
    "$py" deploy/check_migrations.py 2>"$T/e"
    assert_code 2 "без аргументов (CI-режим)"
    "$py" deploy/check_migrations.py --server --base "$b" --head "$h" --prev "$b" 2>"$T/e"
    assert_code 2 "неизвестный аргумент"
    assert_grep "$T/e" 'unrecognized arguments: --prev'
    "$py" deploy/check_migrations.py --server --base "$b" --head "$h" extra 2>"$T/e"
    assert_code 2 "лишний позиционный аргумент"
    assert_grep "$T/e" 'unrecognized arguments: extra'
    "$py" deploy/check_migrations.py --server --base "$b" --head 2>"$T/e"
    assert_code 2 "--head без значения"
    assert_grep "$T/e" 'argument --head: expected one argument'
    "$py" deploy/check_migrations.py --server --list-local-apps 2>"$T/e"
    assert_code 2 "взаимоисключающие режимы"
    assert_grep "$T/e" 'not allowed with argument'
    "$py" deploy/check_migrations.py --migrate-to-base 2>"$T/e"
    assert_code 2 "--migrate-to-base без --base"
    assert_grep "$T/e" 'нужен --base'

    # Верные вызовы.
    "$py" deploy/check_migrations.py --server --base "$b" --head "$h"
    assert_code 0 "серверный режим"
    "$py" deploy/check_migrations.py --server "--base=$b" "--head=$h" "--repo=$T/work"
    assert_code 0 "формы --x=значение и --repo"
    "$py" deploy/check_migrations.py --serv --base "$b" --head "$h"
    assert_code 0 "сокращение длинной опции (allow_abbrev)"
    assert_eq myprofile "$("$py" deploy/check_migrations.py --list-local-apps)" "--list-local-apps"
    "$py" deploy/check_migrations.py --check-packages
    assert_code 0 "--check-packages"
    return 0
}

t_harness_curl_data_is_form_decoded() {
    local raw='a+b&c=d%41'
    # --data-urlencode: значение кодирует curl — Telegram получает его в точности.
    printf 'url = "https://api.telegram.org/bottg-secret-123/sendMessage"\ndata-urlencode = "chat_id=42"\ndata-urlencode = "text=%s"\n' "$raw" |
        curl -sS --config - >/dev/null
    assert_code 0
    assert_eq "$raw" "$(cat "$STUB_DIR/tg/1.txt")" "--data-urlencode в конфиге"
    printf '%s\n' "$raw" >"$T/msg"
    curl -sS --data-urlencode "chat_id=42" --data-urlencode "text@$T/msg" \
        --resolve api.telegram.org:443:127.0.0.1 https://api.telegram.org/botX/sendMessage >/dev/null
    assert_eq "$raw" "$(cat "$STUB_DIR/tg/2.txt")" "--data-urlencode text@файл"

    # --data: тело уходит как есть, Telegram декодирует форму: + → пробел, %41 → A, & делит поля.
    printf 'url = "https://api.telegram.org/bottg-secret-123/sendMessage"\ndata = "chat_id=42"\ndata = "text=%s"\n' "$raw" |
        curl -sS --config - >/dev/null
    assert_eq 'a b' "$(cat "$STUB_DIR/tg/3.txt")" "--data в конфиге искажает текст"
    curl -sS -d "chat_id=7&text=x%41+y" https://api.telegram.org/botX/sendMessage >/dev/null
    assert_eq 'xA y' "$(cat "$STUB_DIR/tg/4.txt")" "-d в argv"
    assert_grep "$STUB_DIR/tg/4.meta" '^chat_id=7$'
    curl -sS --data-raw "text=$raw" https://api.telegram.org/botX/sendMessage >/dev/null
    assert_eq 'a b' "$(cat "$STUB_DIR/tg/5.txt")" "--data-raw"
    return 0
}
