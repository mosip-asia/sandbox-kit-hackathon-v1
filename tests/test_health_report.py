"""The health report names the deployment, never calls an unread part healthy, and never shows the webhook address."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT / 'scripts/diagnostics'), str(KIT / 'scripts/operations'), str(KIT / 'scripts/implementation')]
import health_report as report

FOUND = {'deployment': 'held', 'environment': 'demo', 'profile': 'rdi-reference', 'domain': 'demo.example.test', 'chain_id': 'chain-123456', 'power': 'running',
         'servers': 2, 'servers_running': 2, 'complete': True, 'repository': 'https://github.com/example/kit'}
LIVE = {'nodes': [('n-1', True), ('n-2', True)], 'unready': [], 'root': 200}
ADDRESS = 'https://discord.com/api/webhooks/123/' + 'x' * 20


def pod(namespace, name, ready='True', phase='Running', owner='ReplicaSet'):
    return {'metadata': {'namespace': namespace, 'name': name, 'ownerReferences': [{'kind': owner}]},
            'status': {'phase': phase, 'conditions': [{'type': 'Ready', 'status': ready}]}}


class Message(unittest.TestCase):
    def test_a_healthy_report_has_everything_asked_for(self):
        healthy, text = report.message(FOUND, LIVE)
        self.assertTrue(healthy)
        for part in ('[HEALTHY]', 'rdi-reference', 'chain-123456', 'https://demo.example.test/ (HTTP 200)', 'https://github.com/example/kit', 'ready: 2 of 2', 'n-1: Ready'):
            self.assertIn(part, text)

    def test_hackathon_has_no_landing_page_so_register_id_is_checked(self):
        hackathon = dict(FOUND, profile='hackathon')
        healthy, text = report.message(hackathon, LIVE)
        self.assertTrue(healthy)
        self.assertIn('Register ID URL: https://register.demo.example.test/ (HTTP 200)', text)
        self.assertEqual((report.site(hackathon), report.site(FOUND)), ('register.demo.example.test', 'demo.example.test'))

    def test_any_bad_or_unread_part_needs_attention(self):
        for change in ({'nodes': [('n-1', True), ('n-2', False)]}, {'nodes': None}, {'nodes': []}, {'unready': ['a/b']}, {'unready': None}, {'root': 503}, {'root': None}):
            healthy, text = report.message(FOUND, dict(LIVE, **change))
            self.assertFalse(healthy, change)
            self.assertIn('[NEEDS ATTENTION]', text)
        self.assertFalse(report.message(dict(FOUND, complete=False), LIVE)[0])
        self.assertFalse(report.message(dict(FOUND, power='mixed', servers_running=1), {})[0])

    def test_a_pause_is_reported_as_a_pause_and_not_as_a_fault(self):
        healthy, text = report.message(dict(FOUND, power='stopped', servers_running=0), {})
        self.assertTrue(healthy)
        self.assertIn('[PAUSED]', text)
        self.assertNotIn('could not be read', text)

    def test_a_long_list_stays_within_the_channel_limit(self):
        text = report.message(FOUND, dict(LIVE, unready=['namespace/' + 'p' * 200 + str(n) for n in range(90)]))[1]
        self.assertLessEqual(len(text), 1800)


class Reading(unittest.TestCase):
    def test_finished_jobs_and_the_standby_broker_are_not_faults(self):
        rows = {'items': [pod('a', 'ok'), pod('a', 'down', 'False'), pod('a', 'done', 'False', 'Succeeded'), pod('a', 'old-attempt', 'False', 'Failed', 'Job'),
                          pod('activemq', 'activemq-activemq-artemis-slave-0', 'False'), pod('activemq', 'activemq-activemq-artemis-master-0', 'False')]}
        self.assertEqual(report.unready_pods(rows), ['a/down', 'activemq/activemq-activemq-artemis-master-0'])

    def test_a_node_without_a_ready_answer_is_not_ready(self):
        unknown = {'metadata': {'name': 'n'}, 'status': {'conditions': [{'type': 'Ready', 'status': 'Unknown'}]}}
        self.assertEqual(report.nodes_of({'items': [unknown]}), [('n', False)])


class Sending(unittest.TestCase):
    def run_send(self, found, cluster=None):
        sent = []
        with tempfile.TemporaryDirectory() as name:
            work = Path(name)
            if found is not None:
                (work / 'found.json').write_text(json.dumps(found))
            with mock.patch.object(report, 'post', lambda url, text: sent.append(text)), mock.patch.object(report, 'root_status', return_value=200), \
                    mock.patch.object(report, 'read_cluster', cluster or (lambda _: {'nodes': LIVE['nodes'], 'unready': []})), contextlib.redirect_stdout(io.StringIO()):
                try:
                    report.send('demo', work, 'kubectl', ADDRESS)
                except report.Refused:
                    pass
        return sent

    def test_an_environment_with_nothing_deployed_is_named(self):
        nothing = {'deployment': 'none', 'environment': 'demo', 'repository': 'r'}
        self.assertIn('demo: nothing is deployed', self.run_send(nothing)[0])

    def test_a_failure_to_read_is_still_reported(self):
        self.assertIn('demo: the deployment could not be read', self.run_send(None)[0])
        self.assertIn('Cluster nodes: could not be read', self.run_send(FOUND, cluster=mock.Mock(side_effect=OSError()))[0])

    def test_a_refused_message_fails_without_showing_the_address(self):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as name, mock.patch.dict(os.environ, {'KIT_NODE_ALERT_WEBHOOK_URL': ADDRESS}), \
                mock.patch.object(report, 'send', side_effect=OSError(ADDRESS)), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(report.main(['send', '--environment', 'demo', '--work', name]), 2)
            self.assertNotIn('KIT_NODE_ALERT_WEBHOOK_URL', os.environ)
        self.assertNotIn('webhooks', out.getvalue())


class Workflow(unittest.TestCase):
    TEXT = (KIT / '.github/workflows/sandbox-kit-health-report.yml').read_text()

    def test_it_runs_only_when_an_authorized_person_starts_it(self):
        self.assertIn("'on':\n  workflow_dispatch:\n", self.TEXT)
        self.assertNotIn('schedule', self.TEXT)
        self.assertEqual(self.TEXT.count('- uses: ./.github/actions/verify-authorized-actor\n'), 2)

    def test_each_environment_is_read_with_its_own_role(self):
        self.assertIn('environment: ${{ fromJSON(needs.selected.outputs.environments) }}', self.TEXT)
        self.assertIn('export_kit_scope.py --environment "$REPORT_ENVIRONMENT"', self.TEXT)
        self.assertIn('find --environment "$REPORT_ENVIRONMENT"', self.TEXT)
        self.assertIn('fail-fast: false', self.TEXT)

    def test_it_is_read_only_and_refused_without_a_webhook(self):
        self.assertNotIn('with_guard.py', self.TEXT)
        self.assertNotIn(': write', self.TEXT.replace('id-token: write', ''))
        self.assertIn('Require the webhook secret', self.TEXT)


if __name__ == '__main__':
    unittest.main()
