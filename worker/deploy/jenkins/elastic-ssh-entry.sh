#!/bin/sh
# Forced command for the CI-only key on a provisioned elastic node.
set -eu
root=/opt/goldbach-overflow

check_cpu_admission() {
    if test -f /etc/goldbach-elastic/cpu-admission.env; then
        systemctl is-active --quiet goldbach-elastic-cpu-admission.service
    fi
}

case "${SSH_ORIGINAL_COMMAND-}" in
    ready)
        test -f "$root/base/PROOF_MERGE_REVISION" || test -f "$root/base/REVISION"
        test -f "$root/base/CATALOGUE_REVISION"
        test -x "$root/base/lean/.lake/build/bin/checklemma"
        test -x "$root/toolchains/lean-4.36.0/bin/lean"
        if test -f "$root/native-worker"; then
            test -x /usr/bin/systemd-run
            id lean-runner >/dev/null
            systemctl is-active --quiet goldbach-elastic-zram.service
            check_cpu_admission
        else
            test -x "$root/toolchains/gvisor/runsc"
        fi
        printf 'ready\n'
        ;;
    verify)
        set --
        if test -f "$root/native-worker"; then
            check_cpu_admission
            set -- --native
            if test -d "$root/cache/community"; then
                set -- "$@" --dep-cache "$root/cache/community"
            fi
        fi
        exec timeout --kill-after=20s 7180s /usr/bin/python3 -B "$root/controller/overflow_worker.py" \
            --base "$root/base" --toolchain "$root/toolchains/lean-4.36.0" \
            --ownership-check "$root/controller/build-ownership.sh" --lock "$root/runner/worker.lock" "$@"
        ;;
    *)
        exit 64
        ;;
esac
