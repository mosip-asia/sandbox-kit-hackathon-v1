#!/usr/bin/env python3
"""Stop Ubuntu's automatic updates on a Kit host, and report what they did. Runs on the host itself, as root, standard library only.

  host_updates.py --apply      write the settings, mask the two update timers, then report
  host_updates.py              report only; changes nothing

Why: on 20 December 2026 the daily update window restarted host services on every server of a running environment. On two of them RKE2 then
kept failing and starting again, so Keycloak and other workloads dropped out until the hosts were rebooted. Updates are now installed only when an
operator chooses. `needrestart` is also told never to restart RKE2, so a planned package install cannot do it either.

It never stops an update that is already running, restarts a service or reboots a host. Running it again changes nothing."""
import argparse
import datetime as dt
import glob
import gzip
import json
import os
from pathlib import Path
import re
import subprocess
import sys

TIMERS = ('apt-daily.timer', 'apt-daily-upgrade.timer')
SERVICES = ('apt-daily.service', 'apt-daily-upgrade.service')
RKE2 = ('rke2-server', 'rke2-agent')
SETTINGS = {
    # Read last (99), so it wins over Ubuntu's own 20auto-upgrades.
    'etc/apt/apt.conf.d/99-sandbox-kit-no-automatic-updates':
        '// Written by the Sandbox Kit: updates are installed when an operator chooses.\n'
        'APT::Periodic::Enable "0";\nAPT::Periodic::Update-Package-Lists "0";\nAPT::Periodic::Download-Upgradeable-Packages "0";\n'
        'APT::Periodic::Unattended-Upgrade "0";\n',
    'etc/needrestart/conf.d/sandbox-kit-rke2.conf':
        '# Written by the Sandbox Kit: never restart RKE2 after a package install.\n'
        '$nrconf{override_rc}{qr(^rke2-(server|agent))} = 0;\n',
}
SINCE = '-48h'
RKE2_LINE = re.compile(r'level=(fatal|error)|Failed|Main process exited|Scheduled restart job|Stopping|Stopped|Started|panic', re.I)


def call(argv, run=subprocess.run):
    """(exit code, output) of one command; a missing or slow tool is reported as a failure, never guessed."""
    try:
        result = run(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60)
        return result.returncode, result.stdout.decode('utf-8', 'replace')
    except (OSError, subprocess.SubprocessError):
        return 127, ''


def apply(root=Path('/'), run=subprocess.run):
    for name, text in SETTINGS.items():
        path = root / name
        if path.is_symlink():
            raise ValueError('A settings path is a link')
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists() or path.read_text() != text:
            path.write_text(text)
        path.chmod(0o644)
    # `--now` stops the timers only. A running update service is left to finish.
    code, _ = call(['systemctl', 'mask', '--now', *TIMERS], run)
    if code:
        raise RuntimeError('The update timers could not be masked')


def upgrades(root=Path('/'), limit=6):
    """The last package runs from apt's own history: when, how many packages, whether automatic, and the kernel or systemd among them."""
    rows = []
    for name in sorted(glob.glob(str(root / 'var/log/apt/history.log*'))):
        try:
            with (gzip.open if name.endswith('.gz') else open)(name, 'rt', encoding='utf-8', errors='replace') as stream:
                text = stream.read()
        except OSError:
            continue
        for block in text.split('\n\n'):
            fields = dict(line.split(': ', 1) for line in block.splitlines() if ': ' in line)
            if not fields.get('Start-Date'):
                continue
            names = re.findall(r'([a-z0-9][a-z0-9.+-]*):(?:amd64|all|arm64)', ' '.join(fields.get(k, '') for k in ('Install', 'Upgrade')))
            rows.append({'start': ' '.join(fields['Start-Date'].split()), 'end': ' '.join(fields.get('End-Date', '').split()), 'packages': len(names),
                         'automatic': 'unattended-upgrade' in fields.get('Commandline', ''),
                         'notable': sorted({n for n in names if re.match(r'(linux-image|systemd$|libc6$|containerd|cloud-init$|needrestart$|nfs-)', n)})[:8]})
    return sorted(rows, key=lambda row: row['start'])[-limit:]


def report(root=Path('/'), run=subprocess.run):
    result = {'time': dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}
    result['timers'] = {t: (call(['systemctl', 'is-enabled', t], run)[1].strip() or 'unknown') for t in TIMERS}
    result['settings'] = all((root / name).is_file() and (root / name).read_text() == text for name, text in SETTINGS.items())
    result['automatic_updates'] = 'off' if result['settings'] and set(result['timers'].values()) == {'masked'} else 'on'
    result['update_running'] = any(call(['systemctl', 'is-active', s], run)[1].strip() in ('active', 'activating') for s in SERVICES)
    result['kernel'] = os.uname().release
    result['kernels_installed'] = sorted(p.name[len('vmlinuz-'):] for p in (root / 'boot').glob('vmlinuz-*'))[:8]
    result['reboot_required'] = (root / 'run/reboot-required').exists()
    result['upgrades'] = upgrades(root)
    result['rke2'] = {}
    for unit in RKE2:
        shown = dict(line.split('=', 1) for line in call(['systemctl', 'show', unit, '--property=LoadState,ActiveState,SubState,NRestarts'], run)[1].splitlines() if '=' in line)
        if shown.get('LoadState') != 'loaded' or shown.get('ActiveState') == 'inactive':
            continue                      # an RKE2 install carries both units; only the one this host uses is active
        code, journal = call(['journalctl', '-u', unit, '--since', SINCE, '--no-pager', '-o', 'short-iso'], run)
        lines = journal.splitlines()
        result['rke2'][unit] = {'state': '%s/%s' % (shown.get('ActiveState'), shown.get('SubState')), 'restarts': shown.get('NRestarts', 'unknown'),
                                'starts_48h': sum(1 for line in lines if re.search(r'systemd\[1\]: Started ', line)) if code == 0 else None,
                                'failures_48h': sum(1 for line in lines if 'Failed with result' in line) if code == 0 else None,
                                'fatal': [line[:400] for line in lines if 'level=fatal' in line][-5:],
                                'journal': [line[:400] for line in lines if RKE2_LINE.search(line)][-150:]}
    result['update_journal'] = [line[:300] for line in call(['journalctl', '-u', 'apt-daily-upgrade.service', '--since', SINCE, '--no-pager', '-o', 'short-iso'], run)[1].splitlines()][-60:]
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        raise SystemExit('Root is required')
    if args.apply:
        apply()
    print(json.dumps(report()))


if __name__ == '__main__':
    main()
