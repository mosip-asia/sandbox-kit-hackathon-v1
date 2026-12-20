"""Node alerts: off without the secret, one receiver for node alerts only, and an address that is never printed."""
import base64
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT / 'scripts/diagnostics'), str(KIT / 'scripts/operations'), str(KIT / 'scripts/implementation'), str(KIT / 'tests')]
from kit_environments import reference_identity
import node_alerts
import workflow_graph

SLACK = 'https://hooks.slack.com/services/' + 'T000/B000/' + 'x' * 24
DISCORD = 'https://discord.com/api/webhooks/1234/' + 'y' * 20
CHART_DEFAULT = "global:\n  resolve_timeout: 5m\nreceivers:\n- name: \"null\"\nroute:\n  receiver: \"null\"\n"


class FakeCluster:
    def __init__(self, configuration=CHART_DEFAULT, annotations=None, loaded=SLACK):
        self.secret = {'kind': 'Secret', 'metadata': {'name': node_alerts.SECRET, 'resourceVersion': '7', 'managedFields': [], 'labels': {'app': 'x'}},
                       'data': {'alertmanager.yaml': base64.b64encode(configuration.encode()).decode(), 'rancher_defaults.tmpl': 'a2VlcA=='}}
        if annotations:
            self.secret['metadata']['annotations'] = annotations
        self.loaded, self.replaced, self.arguments = loaded, None, []

    def admin(self, *argv, data=None, check=True):
        self.arguments.append(argv)
        if argv[0] == 'replace':
            self.replaced = json.loads(data)
            return 0, b'', b''
        if '--raw' in argv:
            original = json.dumps(node_alerts.configuration(self.loaded, 'sandboxkit')) if self.loaded else 'receivers: []'
            return 0, json.dumps({'config': {'original': original}}).encode(), b''
        return 0, json.dumps(self.secret).encode(), b''


class NodeAlerts(unittest.TestCase):
    def test_only_slack_and_discord_addresses_are_accepted(self):
        self.assertEqual(node_alerts.destination(SLACK + '\n'), SLACK)
        for given in (DISCORD, DISCORD + '/', DISCORD + '/slack'):
            self.assertEqual(node_alerts.destination(given), DISCORD + '/slack')
        for bad in ('', None, 'https://hooks.slack.com/triggers/T000/1/x', 'http://hooks.slack.com/services/a/b/c', 'https://example.org/hook', SLACK + '?x=1', 'https://hooks.slack.com.example.org/services/a', SLACK + '\nhttps://x'):
            with self.subTest(bad=bad), self.assertRaisesRegex(node_alerts.Refused, 'not_a_slack_or_discord'):
                node_alerts.destination(bad)

    def test_the_receiver_gets_node_alerts_only_and_everything_else_stays_silent(self):
        cluster = FakeCluster()
        node_alerts.install(cluster, node_alerts.read_secret(cluster), SLACK, 'sandboxkit')
        saved = cluster.replaced
        got = json.loads(base64.b64decode(saved['data']['alertmanager.yaml']))
        self.assertEqual(got['route']['receiver'], 'null')
        self.assertEqual([(row['receiver'], row['matchers']) for row in got['route']['routes']],
                         [(node_alerts.receiver(SLACK), ['alertname =~ "KubeNodeNotReady|KubeNodeUnreachable|KubeNodeReadinessFlapping"'])])
        self.assertEqual([row['name'] for row in got['receivers']], ['null', node_alerts.receiver(SLACK)])
        self.assertEqual(got['receivers'][1]['slack_configs'][0]['api_url'], SLACK)
        self.assertEqual((saved['metadata']['resourceVersion'], saved['data']['rancher_defaults.tmpl'], saved['metadata']['labels']), ('7', 'a2VlcA==', {'app': 'x'}))
        self.assertNotIn(SLACK, str(cluster.arguments))                      # standard input only: a process list shows arguments

    def test_receivers_configured_by_someone_else_are_kept_and_its_own_are_replaced(self):
        for other in (CHART_DEFAULT + '- name: ops\n  email_configs:\n  - to: a@example.org\n', '{"receivers": [{"name": "ops", "webhook_configs": []}]}'):
            cluster = FakeCluster(other)
            with self.assertRaisesRegex(node_alerts.Refused, 'already_has_other_receivers'):
                node_alerts.install(cluster, node_alerts.read_secret(cluster), SLACK, 'sandboxkit')
            self.assertIsNone(cluster.replaced)
        own = FakeCluster(json.dumps(node_alerts.configuration(SLACK, 'sandboxkit')), {node_alerts.MARK: 'sandboxkit'})
        node_alerts.install(own, node_alerts.read_secret(own), DISCORD + '/slack', 'sandboxkit')
        self.assertIsNotNone(own.replaced)

    def test_a_refused_test_message_or_a_configuration_that_is_not_loaded_fails(self):
        for error in (urllib.error.HTTPError(SLACK, 404, 'no_service', {}, io.BytesIO()), urllib.error.URLError(SLACK)):
            with self.assertRaises(node_alerts.Refused) as caught:
                node_alerts.send_test(SLACK, 'sandboxkit', opener=mock.Mock(side_effect=error))
            self.assertEqual(str(caught.exception), 'webhook_refused_the_test_message')
        node_alerts.wait_until_loaded(FakeCluster(), SLACK, attempts=1)
        with self.assertRaisesRegex(node_alerts.Refused, 'did_not_load'):
            node_alerts.wait_until_loaded(FakeCluster(loaded=None), SLACK, attempts=2, sleep=lambda _: None)
        with self.assertRaisesRegex(node_alerts.Refused, 'did_not_load'):      # the previous address is still the loaded one
            node_alerts.wait_until_loaded(FakeCluster(loaded=SLACK), DISCORD + '/slack', attempts=2, sleep=lambda _: None)

    def run_main(self, environment, url, cluster=None, **patches):
        import chain_authorization_dispatch
        import chain_stage_output
        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as work, mock.patch.dict('os.environ', {node_alerts.VARIABLE: url}), \
                mock.patch.object(chain_authorization_dispatch, 'authorization_store'), mock.patch.object(chain_stage_output, 'read', return_value=b'kubeconfig'), \
                mock.patch.object(node_alerts, 'held_environment', return_value={'stages': {'hosts': [[]]}}), \
                mock.patch.object(node_alerts, 'Cluster', return_value=cluster or FakeCluster()), \
                mock.patch.object(node_alerts, 'send_test', **patches) as sent, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = node_alerts.main(['--environment', environment, '--chain-id', 'chain-123456', '--kubectl', 'kubectl', '--work', work + '/w'])
        return code, out.getvalue() + err.getvalue(), sent

    def test_a_run_prints_one_fixed_line_and_never_the_address(self):
        self.assertEqual(self.run_main(reference_identity()['id'], SLACK)[:2], (0, 'Node alerts are on.\n'))
        code, printed, _ = self.run_main(reference_identity()['id'], SLACK, side_effect=RuntimeError('failed for ' + SLACK))
        self.assertEqual((code, printed), (2, 'Node alerts failed: RuntimeError\n'))

    def test_nothing_is_announced_when_the_cluster_cannot_be_read(self):
        cluster = FakeCluster()
        cluster.admin = mock.Mock(side_effect=node_alerts.Refused('kubectl_failed'))
        code, _, sent = self.run_main(reference_identity()['id'], SLACK, cluster)
        self.assertEqual(code, 2)
        sent.assert_not_called()

    def test_the_hackathon_profile_has_no_alertmanager_and_is_refused_before_anything_is_sent(self):
        code, printed, sent = self.run_main('hackathon-small', SLACK)
        self.assertEqual((code, printed), (2, 'Node alerts failed: profile_has_no_alertmanager\n'))
        sent.assert_not_called()

    def test_the_workflow_is_off_without_the_secret_and_the_deploy_never_depends_on_it(self):
        called = workflow_graph.load(KIT / '.github/workflows/sandbox-kit-node-alerts.yml')
        self.assertEqual(set((called.get('on') or called.get(True))), {'workflow_call'})
        self.assertEqual(called['jobs']['configure']['if'], "${{ needs.selected.outputs.enabled == 'true' }}")
        self.assertNotIn('wg-quick', str(called['jobs']['selected']))
        jobs = workflow_graph.load(KIT / '.github/workflows/sandbox-kit-orchestrator.yml')['jobs']
        self.assertIn("inputs.profile == 'rdi-reference'", jobs['node_alerts']['if'])
        self.assertEqual([name for name, job in jobs.items() if 'node_alerts' in (job.get('needs') or [])], ['refuse_deploy_rerun'])

    def test_the_control_turns_alerts_on_after_a_deploy_with_the_same_job_and_fails_without_the_secret(self):
        control = workflow_graph.load(KIT / '.github/workflows/sandbox-kit-node-alerts-control.yml')
        self.assertEqual(set((control.get('on') or control.get(True))), {'workflow_dispatch'})
        steps = control['jobs']['authorize']['steps']
        self.assertIn('verify-authorized-actor', str(steps))
        self.assertIn('app_run_precheck.py', str(steps))
        required = next(step for step in steps if step.get('name') == 'Require the webhook secret')
        self.assertIn('exit 1', required['run'])
        self.assertNotIn('echo "$KIT', required['run'])                     # the address is never printed
        alerts = control['jobs']['alerts']
        self.assertEqual((alerts['needs'], alerts['uses'], alerts['secrets']), (['authorize'], './.github/workflows/sandbox-kit-node-alerts.yml', 'inherit'))
        self.assertNotIn('refuse_rerun', alerts['with'])                    # it is not a deploy, so it may be run again
        called = workflow_graph.load(KIT / '.github/workflows/sandbox-kit-node-alerts.yml')['jobs']['configure']['steps']
        names = [step.get('name') for step in called]
        power = called[names.index('Refuse a paused environment or another operation')]
        self.assertEqual(power['if'], '${{ !inputs.refuse_rerun }}')
        self.assertIn('--require-running', power['run'])
        self.assertLess(names.index(power['name']), names.index('Connect the private cluster network'))


if __name__ == '__main__':
    unittest.main()
