"""Automatic updates are switched off on new and running hosts, and the report shows what they did."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT / 'scripts/operations'), str(KIT / 'scripts/diagnostics'), str(KIT / 'scripts/implementation')]
import host_updates

HISTORY = '''
Start-Date: 2026-12-20  06:39:10
Commandline: /usr/bin/unattended-upgrade
Install: linux-image-7.0.0-1021-aws:amd64 (7.0.0-1021.22, automatic)
Upgrade: cloud-init:amd64 (26.1, 26.2), systemd:amd64 (255.1, 255.2), tzdata:all (1, 2)
End-Date: 2026-12-20  06:41:30

Start-Date: 2026-12-19  07:00:00
Commandline: apt-get install nfs-common
Install: nfs-common:amd64 (1)
End-Date: 2026-12-19  07:00:09
'''


def fake_host(enabled='masked', journal='', mask_code=0, calls=None):
    def run(argv, **_):
        if calls is not None:
            calls.append(argv)
        text, code = '', 0
        if argv[:2] == ['systemctl', 'mask']:
            code = mask_code
        elif argv[:2] == ['systemctl', 'is-enabled']:
            text = enabled
        elif argv[:2] == ['systemctl', 'is-active']:
            text = 'inactive'
        elif argv[:2] == ['systemctl', 'show']:
            text = ('LoadState=loaded\nActiveState=active\nSubState=running\nNRestarts=21\n' if argv[2] == 'rke2-agent'
                    else 'LoadState=loaded\nActiveState=inactive\nSubState=dead\nNRestarts=0\n')
        elif argv[0] == 'journalctl' and 'rke2-agent' in argv:
            text = journal
        return types.SimpleNamespace(returncode=code, stdout=text.encode())
    return run


class HostScript(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_apply_writes_the_settings_masks_the_timers_and_is_repeatable(self):
        calls = []
        for _ in range(2):
            host_updates.apply(self.root, fake_host(calls=calls))
        self.assertEqual(calls, [['systemctl', 'mask', '--now', 'apt-daily.timer', 'apt-daily-upgrade.timer']] * 2)     # no service is stopped or restarted
        self.assertEqual(host_updates.report(self.root, fake_host())['automatic_updates'], 'off')

    def test_the_report_says_on_unless_both_the_settings_and_the_timers_are_off(self):
        self.assertEqual(host_updates.report(self.root, fake_host())['automatic_updates'], 'on')
        host_updates.apply(self.root, fake_host())
        self.assertEqual(host_updates.report(self.root, fake_host(enabled='enabled'))['automatic_updates'], 'on')

    def test_a_timer_that_cannot_be_masked_is_a_failure(self):
        with self.assertRaises(RuntimeError):
            host_updates.apply(self.root, fake_host(mask_code=1))

    def test_a_linked_settings_path_is_refused(self):
        path = self.root / next(iter(host_updates.SETTINGS))
        path.parent.mkdir(parents=True)
        path.symlink_to(self.root / 'elsewhere')
        with self.assertRaises(ValueError):
            host_updates.apply(self.root, fake_host())

    def test_the_report_reads_the_upgrade_history_and_the_rke2_restart_loop(self):
        logs = self.root / 'var/log/apt'
        logs.mkdir(parents=True)
        (logs / 'history.log').write_text(HISTORY)
        journal = '\n'.join(['2026-12-20T13:41:00+0000 h systemd[1]: Started rke2-agent.service - Rancher.',
                             '2026-12-20T13:42:00+0000 h rke2[1]: time="x" level=fatal msg="could not start"',
                             "2026-12-20T13:42:01+0000 h systemd[1]: rke2-agent.service: Failed with result 'exit-code'."] * 3)
        result = host_updates.report(self.root, fake_host(journal=journal))
        self.assertEqual([row['automatic'] for row in result['upgrades']], [False, True])
        self.assertEqual(result['upgrades'][1]['packages'], 4)
        self.assertEqual(result['upgrades'][1]['notable'], ['cloud-init', 'linux-image-7.0.0-1021-aws', 'systemd'])
        self.assertEqual(list(result['rke2']), ['rke2-agent'])                  # the unused unit is left out
        agent = result['rke2']['rke2-agent']
        self.assertEqual((agent['restarts'], agent['starts_48h'], agent['failures_48h'], len(agent['fatal'])), ('21', 3, 3, 3))

    @unittest.skipUnless(shutil.which('perl'), 'perl is not installed')
    def test_needrestart_would_leave_both_rke2_services_alone_and_nothing_else(self):
        text = next(value for name, value in host_updates.SETTINGS.items() if 'needrestart' in name)
        program = ('use strict; our %nrconf = (override_rc => { qr(^dbus) => 0 });\n' + text.replace('$nrconf{', '$main::nrconf{') +
                   'for my $s (qw(rke2-server.service rke2-agent.service ssh.service dbus.service)) { my $r = 1;'
                   ' for my $re (keys %{$main::nrconf{override_rc}}) { $r = $main::nrconf{override_rc}{$re} if $s =~ /$re/ } print "$s=$r\\n" }')
        shown = subprocess.run(['perl', '-e', program], capture_output=True, text=True)
        self.assertEqual(shown.stdout.split(), ['rke2-server.service=0', 'rke2-agent.service=0', 'ssh.service=1', 'dbus.service=0'], shown.stderr)


class NewHosts(unittest.TestCase):
    def test_the_package_step_of_every_profile_switches_updates_off_before_it_installs(self):
        source = (KIT / 'scripts/operations/install_locked_os.py').read_text()
        self.assertLess(source.index('host_updates.apply()'), source.index("'apt-get', '--no-download'"))
        for name in ('foundation_runner.py', 'reference_transport.py'):          # the script is part of the reviewed source
            self.assertIn("'host_updates.py'", (KIT / 'scripts/operations' / name).read_text())


if __name__ == '__main__':
    unittest.main()
