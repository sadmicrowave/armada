#!/bin/bash
# Route: an UPGRADE. A worker installed by an OLDER release is brought to the current one with the update tool it already has (the path `arm-admin apply` takes: sudo arm-update --rev). The old tool renders
# the new release's templates, so anything new in them that the old tool cannot fill refuses the install: seen on the first `arm-admin apply` of the shared-computer release, on all three workers
# ("the template uses {{resources}} but no value is defined for it"), which no fresh-install route could show.
# Then the shared-computer limits are switched on and off in armada.toml and the drop-in is checked against real systemd.
# The older release is E2E_FROM_REV (default: d707e79, the first revision with the armada names; release-0.1.0 predates the rename and there is no migration across it, so it cannot be upgraded in place); scripts/e2e-routes unpacks it into /opt/arm-old.
export SRC=/opt/arm-rel
. "$(dirname "$0")/../lib.sh"
NEW=/opt/arm-src; OLD=/opt/arm-old
UPD=/usr/local/sbin/arm-update
git config --system url."$SRC".insteadOf https://releases.example.test/armada.git
git_rel() { git -C $SRC -c user.name=e2e -c user.email=e2e@example.com "$@"; }

step "Prepare the machine with the OLD release as the release source"
prepare_system
mkdir -p $SRC && cp -a $OLD/. $SRC/ && git -C $SRC init -q -b main && git_rel add -A && git_rel commit -qm "old release"
OLD_REV=$(git_rel rev-parse HEAD)
prepare_checkout
check "the old release is what is checked out" test -f $SRC/src/armada/update.py

step "arm-setup install with the OLD release"
chmod -R a+rX $SRC
install_github >/tmp/e2e-install.out 2>&1; rc=$?
tail -12 /tmp/e2e-install.out
check "the old release installed" test $rc -eq 0
check "the worker records the old revision" bash -c "grep -q ${OLD_REV:0:9} /etc/$NAME/installed-rev"
check "the old release's own tool is what is installed" test -x $UPD
# state and configuration the person made under the OLD release: all of it must still be there after the upgrade
as_admin arm-run setup >/dev/null 2>&1
check "a job goes through the loop under the old release" bash -c "as_admin arm-run submit sys-status --wait --timeout 240 >/tmp/e2e-job-old.out 2>&1"
printf '\n# e2e-marker: the person edited this file\n' >> /etc/$NAME/armada.toml
echo kept > /var/lib/$NAME/state/e2e-marker
OLD_UNIT_HASH=$(sha256sum /etc/systemd/system/$NAME-step.service | cut -d' ' -f1)
RES_BEFORE=$(rgit -C /var/lib/$NAME/results log --oneline 2>/dev/null | wc -l)

step "The current release becomes the release source, and the OLD tool installs it"
git_rel rm -rqf . >/dev/null; find $SRC -mindepth 1 -maxdepth 1 ! -name .git -exec rm -rf {} +
cp -a $NEW/. $SRC/ && git_rel add -A && git_rel commit -qm "current release"
NEW_REV=$(git_rel rev-parse HEAD)
chmod -R a+rX $SRC
python3 - <<PY                                                    # the release source must be an https address; git is told that address is this checkout (the install recorded the author's GitHub address, which this machine cannot reach)
import re
p = "/etc/armada/armada.toml"
t = open(p).read()
t = re.sub(r'(?m)^source = .*\n', '', t.split("[updates]")[0]) + "[updates]" + t.split("[updates]")[1] if "[updates]" in t else t + "\n[updates]\n"
t = t.replace("[updates]", '[updates]\nsource = "https://releases.example.test/armada.git"', 1) if 'source = "https://releases.example.test/armada.git"' not in t else t
open(p, "w").write(t)
PY
grep -n -A3 '^\[updates\]' /etc/$NAME/armada.toml
$UPD --rev $NEW_REV >/tmp/e2e-upgrade.out 2>&1; rc=$?
tail -15 /tmp/e2e-upgrade.out
check "the old update tool installed the current release (rc $rc)" test $rc -eq 0
check "the worker records the current revision" bash -c "grep -q ${NEW_REV:0:9} /etc/$NAME/installed-rev"
check "the installed code is the current release's" bash -c "! diff -rq -x __pycache__ $NEW/src/armada /opt/$NAME/lib/armada"
check "the old release and the current one are different revisions" test "$OLD_REV" != "$NEW_REV"
check "the person's configuration survived (edit kept, same file)" grep -q e2e-marker /etc/$NAME/armada.toml
check "the worker's state survived" test "$(cat /var/lib/$NAME/state/e2e-marker)" = kept
check "the results the old release recorded are still there" bash -c "test $(rgit -C /var/lib/$NAME/results log --oneline 2>/dev/null | wc -l) -ge $RES_BEFORE"
check "the step unit has no placeholder left and no limits (none were asked for)" bash -c "! grep -q '{{' /etc/systemd/system/$NAME-step.service && ! test -e /etc/systemd/system/$NAME-step.service.d/resources.conf"
check "nothing failed and the loop is still running" bash -c "systemctl is-active $NAME-fetch.timer $NAME-step.timer | sort -u | grep -qx active && ! systemctl --failed --no-legend | grep -q $NAME"
check "a job goes through the loop after the upgrade" bash -c "as_admin arm-run submit sys-status --wait --timeout 240 >/tmp/e2e-job.out 2>&1"
$UPD --rev $NEW_REV >/tmp/e2e-settle.out 2>&1          # the first install ran the OLD tool's code, so it may render a file (the sudoers rule) a little differently from the new code: one more run settles that, and that run is the new tool on its own release
$UPD --rev $NEW_REV >/tmp/e2e-again.out 2>&1
check "installing the same release again changes nothing" bash -c "grep -qi 'Installed' /tmp/e2e-again.out && ! grep -q '^ *Updated' /tmp/e2e-again.out"

step "Resource limits for a shared computer: written as a drop-in, honoured by systemd, removed again"
CONF=/etc/$NAME/armada.toml
printf '\n[availability]\ncpu_weight = 20\nmemory_max_percent = 50\nnice = 10\n' >> $CONF
$UPD --no-sandbox-test --rev $NEW_REV >/tmp/e2e-limits.out 2>&1; rc=$?
tail -6 /tmp/e2e-limits.out
check "the update with limits set succeeded" test $rc -eq 0
check "the drop-in exists with exactly what was set" bash -c "grep -qx 'CPUWeight=20' /etc/systemd/system/$NAME-step.service.d/resources.conf && grep -qx 'Nice=10' /etc/systemd/system/$NAME-step.service.d/resources.conf"
check "systemd reports the limits on the step service" bash -c "systemctl show $NAME-step.service -p CPUWeight -p Nice | sort | tr '\n' ' ' | grep -q 'CPUWeight=20 Nice=10'"
python3 - <<'PY'
import re
p = "/etc/armada/armada.toml"
t = open(p).read()
t = re.sub(r"\n\[availability\].*?(?=\n\[|\Z)", "\n", t, flags=re.S)
open(p, "w").write(t)
PY
$UPD --no-sandbox-test --rev $NEW_REV >/tmp/e2e-nolimits.out 2>&1; rc=$?
check "the update with the limits removed succeeded" test $rc -eq 0
check "the drop-in is gone and systemd was told" bash -c "! test -e /etc/systemd/system/$NAME-step.service.d/resources.conf && ! systemctl show $NAME-step.service -p CPUWeight | grep -qx 'CPUWeight=20'"

step "A release whose service sandbox breaks jobs is NOT kept: the previous files are put back and the revision is not recorded"
UNIT=/etc/systemd/system/$NAME-step.service
GOOD_HASH=$(sha256sum $UNIT | cut -d' ' -f1)
git_rel rm -rqf . >/dev/null; find $SRC -mindepth 1 -maxdepth 1 ! -name .git -exec rm -rf {} +
cp -a $NEW/. $SRC/
sed -i 's|^{{sandbox}}$|{{sandbox}}\nInaccessiblePaths=/var/lib|' $SRC/templates/systemd/step.service.in      # a unit that hides the state folder from every job
git_rel add -A && git_rel commit -qm "broken release"
BAD_REV=$(git_rel rev-parse HEAD); chmod -R a+rX $SRC
$UPD --rev $BAD_REV >/tmp/e2e-bad.out 2>&1; rc=$?
tail -8 /tmp/e2e-bad.out
check "the update with a broken sandbox failed (rc $rc)" test $rc -ne 0
check "it said the sandbox check failed" grep -qi "sandbox" /tmp/e2e-bad.out
check "the previous unit file was put back unchanged" test "$(sha256sum $UNIT | cut -d' ' -f1)" = "$GOOD_HASH"
check "the broken revision was not recorded" bash -c "! grep -q ${BAD_REV:0:9} /etc/$NAME/installed-rev && grep -q ${NEW_REV:0:9} /etc/$NAME/installed-rev"
check "the loop still runs and a job still goes through" bash -c "systemctl is-active $NAME-step.timer | grep -qx active && as_admin arm-run submit sys-status --wait --timeout 240 >/tmp/e2e-job-after.out 2>&1"
finish
