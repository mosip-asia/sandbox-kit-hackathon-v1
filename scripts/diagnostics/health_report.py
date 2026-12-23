#!/usr/bin/env python3
"""Post one short health report of the deployed environment to the team's Slack or Discord channel. Read-only: it changes nothing in AWS or the cluster.

  health_report.py find --environment ID --work DIR whether that environment is deployed, its chain and its power state (needs AWS only)
  health_report.py send --environment ID --work DIR [--kubectl PATH]
                                                    read the nodes, pods and root URL, then post (the webhook address is read from KIT_NODE_ALERT_WEBHOOK_URL)

The chain ID is looked up every time, so nothing needs changing after a redeploy. A part that cannot be read is reported as
"could not be read", never as healthy. The address is a credential: it is never printed, and errors are reported as fixed labels only."""
import argparse
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.request

KIT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(KIT / 'scripts/diagnostics'), str(KIT / 'scripts/operations'), str(KIT / 'scripts/implementation')]

import node_alerts
from app_register_id import Cluster, Refused

LIMIT = 1800                                   # Discord refuses a message over 2,000 characters
PASSIVE = ('activemq', 'activemq-activemq-artemis-slave-')          # a standby broker is never ready while the active one works
SHOWN = 8


def find(name, work):
    """One registered environment's deployment, read with that environment's own role. `deployment` is `none` when it holds nothing."""
    import chain_authorization_dispatch as dispatch
    import chain_stage_output
    import deployment_lifecycle as lifecycle
    import kit_environments as ke
    config = ke.load()
    selected = ke.environment(name, config)
    result = {'repository': 'https://github.com/' + config['github']['repository'], 'environment': name, 'deployment': 'none'}
    store = dispatch.authorization_store(name, config)
    found = lifecycle.read_deployment(name, store)
    if found['deployment'] == 'held':
        states = lifecycle.instance_reader(name, config)()
        result.update(deployment='held', profile=selected['profile'], domain=selected['domain'], chain_id=found['chain_id'],
                      power=lifecycle.power(states), servers=len(states), servers_running=states.count('running'))
        stages = (found['state'] or {}).get('stages', {})
        result['complete'] = bool(stages.get('mosip') and stages['mosip'][-1][-1] == 'verified')
        if result['power'] == 'running' and stages.get('hosts'):
            kubeconfig = work / 'admin.kubeconfig'
            with open(kubeconfig, 'xb', opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
                stream.write(chain_stage_output.read(name, found['chain_id'], 'hosts', 'deploy', len(stages['hosts']), 'hosts/main.kubeconfig', store=store))
    (work / 'found.json').write_text(json.dumps(result))
    return result


def nodes_of(document):
    rows = []
    for item in document['items']:
        ready = next((c.get('status') for c in item.get('status', {}).get('conditions', []) if c.get('type') == 'Ready'), None)
        rows.append((item['metadata']['name'], ready == 'True'))
    return sorted(rows)


def unready_pods(document):
    """Namespace/name of every pod that should be serving and is not. Finished Jobs and the passive message broker are left out."""
    rows = []
    for item in document['items']:
        meta, status = item['metadata'], item.get('status', {})
        if status.get('phase') == 'Succeeded' or (meta['namespace'] == PASSIVE[0] and meta['name'].startswith(PASSIVE[1])):
            continue
        if any(owner.get('kind') == 'Job' for owner in meta.get('ownerReferences') or []):
            continue                                    # a failed attempt of a Job is history, not a service that is down
        if not any(c.get('type') == 'Ready' and c.get('status') == 'True' for c in status.get('conditions', [])):
            rows.append('%s/%s' % (meta['namespace'], meta['name']))
    return sorted(rows)


def read_cluster(cluster):
    def get(*argv):
        code, output, _ = cluster.admin('get', *argv, '-o', 'json', check=False)
        if code:
            raise Refused('cluster_could_not_be_read')
        return json.loads(output)
    return {'nodes': nodes_of(get('nodes')), 'unready': unready_pods(get('pods', '-A'))}


def site(found):
    """The page that shows the sandbox answers. Hackathon has no landing page at its root address, so Register ID is asked there."""
    return ('register.' if found['profile'] == 'hackathon' else '') + found['domain']


def root_status(domain, *, opener=urllib.request.urlopen):
    try:
        with opener('https://%s/' % domain, timeout=20) as response:
            return response.status
    except urllib.error.HTTPError as error:
        error.close()
        return error.code
    except (OSError, ValueError):
        return None


def message(found, live, run_url=None):
    """(healthy, text). Healthy only when every part was read and every part is good."""
    if found['deployment'] != 'held':
        return True, 'Sandbox Kit health: %s: nothing is deployed.\nRepository: %s' % (found['environment'], found['repository'])
    paused = found['power'] == 'stopped'
    nodes, unready, root = live.get('nodes'), live.get('unready'), live.get('root')
    healthy = bool(found['power'] == 'running' and found.get('complete') and nodes and all(ok for _, ok in nodes) and unready == [] and root == 200)
    title = 'PAUSED' if paused else 'HEALTHY' if healthy else 'NEEDS ATTENTION'
    lines = ['[%s] Sandbox Kit health: %s' % (title, found['environment']),
             'Profile: %s' % found['profile'], 'Chain ID: %s' % found['chain_id'], '%s: https://%s/ (%s)' % (
                 'Register ID URL' if found['profile'] == 'hackathon' else 'Root URL', site(found), 'not checked while paused' if paused else 'HTTP %d' % root if root else 'no answer'),
             'Repository: %s' % found['repository'], 'Servers running: %d of %d' % (found['servers_running'], found['servers'])]
    if not found.get('complete'):
        lines.append('Deployment: not completed')
    if not paused:
        if nodes:
            lines.append('Cluster nodes ready: %d of %d' % (sum(ok for _, ok in nodes), len(nodes)))
            lines += ['- %s: %s' % (name, 'Ready' if ok else 'NOT READY') for name, ok in nodes]
        else:
            lines.append('Cluster nodes: could not be read')
        if unready is None:
            lines.append('Pods: could not be read')
        else:
            lines.append('Pods not ready: %d' % len(unready))
            lines += ['- ' + name for name in unready[:SHOWN]] + (['- and %d more' % (len(unready) - SHOWN)] if len(unready) > SHOWN else [])
    if run_url:
        lines.append('Run: ' + run_url)
    return healthy or paused, '\n'.join(lines)[:LIMIT]


def post(url, text, *, opener=urllib.request.urlopen):
    request = urllib.request.Request(url, data=json.dumps({'text': text}).encode(), headers={'Content-Type': 'application/json', 'User-Agent': 'sandbox-kit'})
    try:
        with opener(request, timeout=20) as response:
            if 200 <= response.status < 300:
                return
    except urllib.error.HTTPError as error:
        error.close()
    except OSError:                             # its text can carry the address
        pass
    raise Refused('webhook_refused_the_message')


def send(environment, work, kubectl, url):
    try:
        found = json.loads((work / 'found.json').read_text())
    except (OSError, ValueError):
        repository = os.environ.get('GITHUB_REPOSITORY', '')
        post(url, '[NEEDS ATTENTION] Sandbox Kit health: %s: the deployment could not be read.\nRepository: https://github.com/%s' % (environment, repository))
        raise Refused('deployment_could_not_be_read') from None
    live = {}
    if found.get('power') == 'running':
        try:
            live.update(read_cluster(Cluster('', kubectl, work / 'admin.kubeconfig', work)))
        except Exception as error:
            print('The cluster could not be read: ' + type(error).__name__)
        live['root'] = root_status(site(found))
    run = os.environ.get('GITHUB_RUN_ID')
    healthy, text = message(found, live, '%s/actions/runs/%s' % (found['repository'], run) if run else None)
    post(url, text)
    return 'Health report sent: ' + ('nothing needs attention.' if healthy else 'something needs attention.')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('action', choices=('find', 'send'))
    parser.add_argument('--environment', required=True)
    parser.add_argument('--work', type=Path, required=True)
    parser.add_argument('--kubectl', type=Path)
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        args.work.mkdir(parents=True, exist_ok=True, mode=0o700)
        if args.action == 'find':
            print(find(args.environment, args.work).get('power', 'none'))
        else:
            url = node_alerts.destination(os.environ.pop(node_alerts.VARIABLE, ''))        # kubectl does not inherit it
            print(send(args.environment, args.work, args.kubectl, url))
    except Exception as error:
        # A fixed label or an error type only: an error's text can hold the address or cluster details.
        print('Health report failed: ' + (str(error) if isinstance(error, Refused) else type(error).__name__), file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
