#!/usr/bin/env python3
"""Offline regression for the Meet pod artifacts under pods/ (k8s-pods/README.md).

No cluster, kubectl, kustomize or container runtime: it loads every YAML file, follows every
kustomization from k8s-pods/overlays/cowork, and checks the rules of the cowork cluster design (kz5
doc/collaboration_cluster_architecture.md 5.7-5.9, 8, 10.2) and of the shared Cowork/Meet contract.
It also runs the bridge sidecar's drain against a local stand-in of the bridge's REST API.
Known gaps (placeholders that only a build or the cluster can fill) are printed as GAP lines and
do not fail the run; everything else must PASS.

    python3 scripts/test-k8s-pods.py
"""

import ast
import hashlib
import http.server
import importlib.util
import os
import re
import sys
import tempfile
import threading

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PODS = os.path.join(ROOT, 'k8s-pods')
FAILURES = []
GAPS = []
DIGEST = re.compile(r'^[a-z0-9.\-/:]+@sha256:[0-9a-f]{64}$')


def check(condition, message):
    print('%s: %s' % ('PASS' if condition else 'FAIL', message))
    if not condition:
        FAILURES.append(message)


def gap(message):
    print('GAP: %s' % message)
    GAPS.append(message)


def rel(path):
    return os.path.relpath(path, ROOT).replace(os.sep, '/')


def read(path):
    with open(os.path.join(ROOT, path), encoding='utf-8') as handle:
        return handle.read()


def load(path):
    return [doc for doc in yaml.safe_load_all(read(path)) if doc]


# ------------------------------------------------------------------ every YAML file parses
yaml_files = []
for base, _, files in os.walk(PODS):
    for name in files:
        if name.endswith(('.yaml', '.yml')):
            yaml_files.append(os.path.join(base, name))
bad = []
for path in yaml_files:
    try:
        load(rel(path))
    except yaml.YAMLError as err:
        bad.append('%s: %s' % (rel(path), err))
check(not bad, 'every YAML file under k8s-pods/ parses (%d files)%s' % (len(yaml_files), ''.join('\n  ' + b for b in bad)))

# ------------------------------------------------------------------ kustomizations, resolved from the overlay
OBJECTS = []          # (source file, object with namespace applied)
IMAGES = {}           # kustomize image name -> (newName, newTag/digest)
GENERATED = {}        # ConfigMap name -> {key: file path}
MERGED = {}           # ConfigMap name -> literals merged in by an overlay
visited = []


def walk_kustomization(directory, namespace=None):
    kpath = os.path.join(directory, 'kustomization.yaml')
    check(os.path.isfile(kpath), '%s has a kustomization.yaml' % rel(directory))
    if not os.path.isfile(kpath):
        return
    visited.append(rel(directory))
    kust = load(rel(kpath))[0]
    ns = kust.get('namespace', namespace)
    for res in kust.get('resources', []):
        target = os.path.normpath(os.path.join(directory, res))
        if os.path.isdir(target):
            walk_kustomization(target, None)
            continue
        check(os.path.isfile(target), '%s: resource %s exists' % (rel(kpath), res))
        if not os.path.isfile(target):
            continue
        check(not os.path.basename(target).startswith('secret'), '%s: no Secret file is a resource (%s)' % (rel(kpath), res))
        for obj in load(rel(target)):
            if ns and obj['kind'] not in ('Namespace', 'ClusterRole', 'ClusterRoleBinding',
                                          'ValidatingAdmissionPolicy', 'ValidatingAdmissionPolicyBinding'):
                obj.setdefault('metadata', {})['namespace'] = ns
            OBJECTS.append((rel(target), obj))
    for gen in kust.get('configMapGenerator', []):
        if gen.get('behavior') == 'merge':
            MERGED[gen['name']] = dict(l.split('=', 1) for l in gen.get('literals', []))
            continue
        files = {}
        for entry in gen.get('files', []) + gen.get('envs', []):
            key, _, src = entry.rpartition('=') if '=' in entry else (os.path.basename(entry), '', entry)
            path = os.path.normpath(os.path.join(directory, src))
            check(os.path.isfile(path), '%s: generator %s file %s exists' % (rel(kpath), gen['name'], src))
            files[key or os.path.basename(src)] = path
        GENERATED[gen['name']] = files
    for image in kust.get('images', []):
        IMAGES[image['name']] = (image.get('newName', image['name']), image.get('digest') or image.get('newTag'))
    # Components (k8s-pods/overlays/hetzner): their resources join the overlay's, and their
    # strategic-merge patch files (maps only, e.g. the load balancer's annotations) apply to the
    # objects gathered so far. scripts/test-provider-overlays.py renders them exactly.
    for comp in kust.get('components', []):
        walk_kustomization(os.path.normpath(os.path.join(directory, comp)), None)
    for entry in kust.get('patches', []):
        if 'path' not in entry:
            continue
        for patch in load(rel(os.path.join(directory, entry['path']))):
            hits = [o for _, o in OBJECTS if o['kind'] == patch['kind'] and o['metadata']['name'] == patch['metadata']['name']
                    and o['metadata'].get('namespace') == patch['metadata'].get('namespace')]
            check(len(hits) == 1, '%s: patch %s %s targets one object' % (rel(kpath), patch['kind'], patch['metadata']['name']))
            for hit in hits:
                merge_map(hit, patch)


def merge_map(dst, patch):
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(dst.get(key), dict):
            merge_map(dst[key], value)
        else:
            dst[key] = value


walk_kustomization(os.path.join(PODS, 'overlays', 'cowork'))
for name in ('meet-namespace', 'meet-asap', 'meet-events', 'meet-shard', 'meet-haproxy', 'meet-jvb', 'meet-health', 'cluster-autoscaler'):
    check('k8s-pods/%s/k8s' % name in visited, 'the cowork overlay composes k8s-pods/%s' % name)
check('k8s-pods/overlays/hetzner' in visited, 'the cowork overlay includes the Hetzner component k8s-pods/overlays/hetzner')
check(all(not any(o['kind'] == 'Secret' for _, o in OBJECTS) for _ in [0]), 'no Secret object is applied from Git')


def find(kind, name):
    hits = [o for _, o in OBJECTS if o['kind'] == kind and o['metadata']['name'] == name]
    check(len(hits) == 1, '%s %s exists exactly once' % (kind, name))
    return hits[0] if hits else {}


def pod_spec(obj):
    return obj['spec']['template']['spec']


def env_of(container):
    return dict((e['name'], e) for e in container.get('env', []))


# ------------------------------------------------------------------ images
WORKLOADS = [o for _, o in OBJECTS if o['kind'] in ('Deployment', 'StatefulSet', 'DaemonSet')]
for obj in WORKLOADS:
    spec = pod_spec(obj)
    for container in spec.get('initContainers', []) + spec['containers']:
        image = container['image']
        label = '%s/%s' % (obj['metadata']['name'], container['name'])
        check(':latest' not in image and image != 'latest', '%s: no latest tag' % label)
        if image in IMAGES:
            name, tag = IMAGES[image]
            if name in IMAGES and name != image:
                name, tag = IMAGES[name][0], IMAGES[name][1]
            if re.fullmatch(r'0{12}', str(tag)):
                gap('%s runs %s:%s, a placeholder until the meet-web image is built and pushed (no container runtime here)' % (label, name, tag))
            else:
                check(DIGEST.match('%s@%s' % (name, tag)) is not None, '%s: image %s pinned by digest' % (label, name))
        else:
            check(DIGEST.match(image) is not None, '%s: image %s pinned by digest' % (label, image))
containerfile = read('k8s-pods/meet-web/image/Containerfile')
check(re.search(r'^FROM ghcr\.io/jitsi/web:stable-11248-2@sha256:[0-9a-f]{64}$', containerfile, re.M) is not None,
      'meet-web base image is ghcr.io/jitsi/web:stable-11248-2 pinned by digest')
check('DJM_TAG=stable-11248-2' in read('deploy/VERSION'), 'deploy/VERSION still pins stable-11248-2 (the tag every Jitsi image here uses)')
check(all('stable-11248-2@sha256:' in c['image'] for o in WORKLOADS for c in pod_spec(o)['containers'] if 'ghcr.io/jitsi/' in c['image']),
      'every upstream Jitsi image is stable-11248-2 pinned by digest')

# ------------------------------------------------------------------ requests, limits, probes
for obj in WORKLOADS:
    for container in pod_spec(obj)['containers']:
        label = '%s/%s' % (obj['metadata']['name'], container['name'])
        res = container.get('resources', {})
        if label == 'meet-jvb/jvb':
            # Owner (2026-11-25): no CPU limit on the bridge (throttling shows as jitter).
            check(res['requests'].get('cpu') and res['requests'].get('memory') and res['limits'].get('memory') and 'cpu' not in res['limits'],
                  '%s: cpu and memory requests, memory limit, no CPU limit (owner decision)' % label)
            continue
        check(all(res.get(k, {}).get(r) for k in ('requests', 'limits') for r in ('cpu', 'memory')),
              '%s: cpu and memory requests and limits' % label)
        check('readinessProbe' in container and 'livenessProbe' in container, '%s: readiness and liveness probes' % label)
    for container in pod_spec(obj).get('initContainers', []):
        res = container.get('resources', {})
        check(all(res.get(k, {}).get(r) for k in ('requests', 'limits') for r in ('cpu', 'memory')),
              '%s/%s (init): cpu and memory requests and limits' % (obj['metadata']['name'], container['name']))

# ------------------------------------------------------------------ shards
shard0 = find('Deployment', 'meet-shard-0')
shard1 = find('Deployment', 'meet-shard-1')
for shard in (shard0, shard1):
    spec = pod_spec(shard)
    name = shard['metadata']['name']
    terms = spec['affinity']['podAntiAffinity']['requiredDuringSchedulingIgnoredDuringExecution']
    check(shard['spec']['replicas'] == 1 and shard['spec']['strategy']['type'] == 'Recreate', '%s: one pod, Recreate' % name)
    check(any(t['topologyKey'] == 'kubernetes.io/hostname' and t['labelSelector']['matchLabels'] == {'app.kubernetes.io/name': 'meet-shard'} for t in terms),
          '%s: required anti-affinity against every shard pod on the same worker' % name)
    check(spec['nodeSelector'] == {'talkchief.io/pool': 'cowork-wk'}, '%s: runs on the workers' % name)
    by = dict((c['name'], c) for c in spec['containers'])
    check(sorted(by) == ['jicofo', 'prosody', 'web'], '%s: containers web, prosody, jicofo' % name)
    want = {'web': ('50m', '128Mi'), 'prosody': ('100m', '256Mi'), 'jicofo': ('200m', '768Mi')}
    check(all((by[c]['resources']['requests']['cpu'], by[c]['resources']['requests']['memory']) == want[c] for c in want),
          '%s: requests as the design (web 50m/128Mi, prosody 100m/256Mi, jicofo 200m/768Mi)' % name)
    check(by['web']['readinessProbe']['httpGet']['port'] == 'http' and by['prosody']['readinessProbe']['httpGet']['path'] == '/http-bind'
          and by['jicofo']['readinessProbe']['httpGet']['path'] == '/stats',
          '%s: probes on web HTTP, Prosody BOSH /http-bind and Jicofo REST' % name)
    penv = env_of(by['prosody'])
    check(penv['TURN_CREDENTIALS']['valueFrom']['secretKeyRef'] == {'name': 'turn-meet', 'key': 'static-auth-secret'},
          '%s: TURN secret from Secret turn-meet' % name)
    check(penv['TALKCHIEF_EVENTS_SECRET']['valueFrom']['secretKeyRef'] == {'name': 'meet-events', 'key': 'secret'},
          '%s: events secret from Secret meet-events' % name)
    check(all('valueFrom' in penv[k] for k in ('JICOFO_AUTH_PASSWORD', 'JVB_AUTH_PASSWORD')), '%s: XMPP passwords from Secrets' % name)
    check(any(p['containerPort'] == 5222 for p in by['prosody']['ports']), '%s: Prosody listens for bridges on 5222' % name)
    check(spec['securityContext'].get('sysctls') == [{'name': 'net.ipv4.tcp_retries2', 'value': '2'}],
          "%s: pod sysctl net.ipv4.tcp_retries2 = 2, so Prosody's connection to a dead bridge fails within seconds (L20)" % name)
    init = spec['initContainers'][0]
    check('cp /talkchief/talkchief-prosody.cfg.lua /prosody-config/conf.d/zz-talkchief.cfg.lua' in init['command'][-1]
          and {'name': 'prosody-config', 'mountPath': '/prosody-config'} in init['volumeMounts']
          and {'name': 'prosody-config', 'mountPath': '/config'} in by['prosody']['volumeMounts'],
          "%s: the init container puts the Prosody override into Prosody's /config/conf.d (read after the image's jitsi-meet.cfg.lua)" % name)
namespace = find('Namespace', 'meet')
check(namespace['metadata']['labels']['pod-security.kubernetes.io/enforce'] == 'privileged',
      'namespace meet is Pod Security privileged, which admits the shards\' unsafe sysctl (and the bridges\' host network)')
check('allowedUnsafeSysctls: [net.ipv4.tcp_retries2]' in read('k8s-pods/README.md'),
      'k8s-pods/README.md tells Terraform to let the workers\' kubelet accept net.ipv4.tcp_retries2')


def normalize(doc):
    text = yaml.safe_dump(doc, sort_keys=True)
    return text.replace('meet-shard-1', 'meet-shard-N').replace('meet-shard-0', 'meet-shard-N').replace("talkchief.io/shard: '1'", 'S').replace("talkchief.io/shard: '0'", 'S')


check(normalize(shard0) == normalize(shard1), 'shard 1 is identical to shard 0 apart from its number')
services = [o for _, o in OBJECTS if o['kind'] == 'Service' and o['metadata']['name'] in ('meet-shard-0', 'meet-shard-1')]
check(len(services) == 2 and all(s['spec']['type'] == 'ClusterIP' and {p['port'] for p in s['spec']['ports']} == {80, 5222} for s in services),
      'one ClusterIP Service per shard with web 80 and XMPP 5222')

# ------------------------------------------------------------------ shard config drift against deploy/
for name in ('mod_talkchief_room_events.lua', 'mod_talkchief_room_policy.lua', 'mod_talkchief_room_gate.lua', 'mod_talkchief_host_drop.lua'):
    check(read('k8s-pods/meet-shard/k8s/config/plugins/' + name) == read('deploy/prosody/plugins/' + name), 'Prosody module %s is a byte copy of deploy/' % name)
for name in ('custom-config.js', 'custom-interface_config.js'):
    check(read('k8s-pods/meet-shard/k8s/config/' + name) == read('deploy/web/' + name), '%s is a byte copy of deploy/web/' % name)


def env_file(path):
    out = {}
    for line in read(path).splitlines():
        if line.strip() and not line.lstrip().startswith('#'):
            key, _, value = line.partition('=')
            out[key.strip()] = value
    return out


host_env = env_file('deploy/env.talkchief')
shard_env = env_file('k8s-pods/meet-shard/k8s/config/shard.env')
left_out = {'CONFIG', 'HTTP_PORT', 'HTTPS_PORT', 'JVB_ADVERTISE_IPS'}
changed = {'ENABLE_HTTP_REDIRECT', 'JWT_ASAP_KEYSERVER', 'TURN_HOST', 'TURNS_HOST', 'TURNS_PORT'}
drift = sorted(k for k in host_env if k not in left_out | changed and shard_env.get(k) != host_env[k])
check(not drift, 'shard.env keeps every deploy/env.talkchief value except the listed Kubernetes changes%s' % ('' if not drift else ': ' + ', '.join(drift)))
check(not (left_out & set(shard_env)), 'shard.env leaves out host-only keys (CONFIG, HTTP_PORT, HTTPS_PORT, JVB_ADVERTISE_IPS)')
check(shard_env['AUTH_TYPE'] == 'jwt' and shard_env['JWT_ACCEPTED_ISSUERS'] == 'talkchief-cowork' and shard_env['JWT_ACCEPTED_AUDIENCES'] == 'talkchief-meet'
      and shard_env['JWT_SIGN_TYPE'] == 'RS256', 'JWT RS256, issuer talkchief-cowork, audience talkchief-meet')
check(shard_env['JWT_ASAP_KEYSERVER'] == 'http://meet-asap.meet.svc.cluster.local:8080/asap', 'Prosody fetches public keys from the meet-asap Service')
check(shard_env['TALKCHIEF_EVENTS_URL'].startswith('http://meet-events.meet.svc.cluster.local:8080/'), 'room events go to the meet-events relay')
check(shard_env.get('MAX_BRIDGE_PARTICIPANTS') == '15', 'Jicofo max participants per bridge set explicitly (15 per shard, about 30 per CPX22 bridge)')
jicofo_conf = read('k8s-pods/meet-shard/k8s/config/custom-jicofo.conf')
check('jicofo.bridge.max-bridge-participants = 15' in jicofo_conf and 'jicofo.bridge.max-bridge-participants-per-interval = 30' in jicofo_conf,
      'custom-jicofo.conf: max-bridge-participants 15, max-bridge-participants-per-interval 30')
hocon = dict(re.findall(r'^\s*(jicofo\.[a-z.\-]+)\s*=\s*(.+?)\s*$', jicofo_conf, re.M))
check(hocon.get('jicofo.bridge.health-checks.interval') == '1 second' and hocon.get('jicofo.bridge.health-checks.retry-delay') == '1 second',
      'custom-jicofo.conf: bridge health check every second, retry 1 s after a timeout (L20; defaults 10 s / 5 s)')
prosody_override = ' '.join(l for l in read('k8s-pods/meet-shard/k8s/config/talkchief-prosody.cfg.lua').splitlines() if not l.lstrip().startswith('--'))
check(prosody_override.split() == ['VirtualHost', '"auth.meet.jitsi"', 'smacks_hibernation_time', '=', '1'],
      "talkchief-prosody.cfg.lua: only the bridges' host auth.meet.jitsi, stream-management hibernation 1 s instead of 15 s (L20)")
check('XMPP_AUTH_DOMAIN' not in shard_env, "shard.env keeps the image's auth domain auth.meet.jitsi, the host the override names")
check('config/talkchief-prosody.cfg.lua' in read('k8s-pods/meet-shard/k8s/kustomization.yaml'), 'the Prosody override is in the meet-shard-web ConfigMap')
check('jicofo.bridge.health-checks.use-presence' not in hocon and 'jicofo.xmpp.client.reply-timeout' not in hocon,
      'custom-jicofo.conf: health checks stay IQ-based and the XMPP reply timeout keeps its default')
code = lambda text: '\n'.join(l for l in text.splitlines() if not l.lstrip().startswith('#'))
meet_conf = code(read('k8s-pods/meet-shard/k8s/config/custom-meet.conf'))
host_conf = read('deploy/web/custom-meet.conf')
locations = lambda text: set(re.findall(r'^\s*location\s+([^{]+?)\s*\{', text, re.M))
check(locations(meet_conf) == locations(host_conf) | {'= /talkchief-shard-health'}, 'custom-meet.conf keeps every location of deploy/ and adds the shard health page')
check('10.1.0.46' not in meet_conf and '127.0.0.11' not in meet_conf and meet_conf.count('set $tccowork cowork-app.cowork.svc.cluster.local:8065;') == 2
      and meet_conf.count('proxy_set_header Host cowork.talkchief.io;') == 2,
      'custom-meet.conf reaches Cowork at cowork-app.cowork.svc:8065 with Host cowork.talkchief.io, no host addresses')
events_conf = code(read('k8s-pods/meet-events/k8s/events.conf'))
check('set $tccowork cowork-app.cowork.svc.cluster.local:8065;' in events_conf and 'proxy_pass http://$tccowork/api/v4/talkchief/meetings/events;' in events_conf and 'proxy_set_header Host cowork.talkchief.io;' in events_conf
      and '10.1.0.46' not in events_conf, 'the events relay forwards to cowork-app.cowork.svc:8065 with Host cowork.talkchief.io')

# ------------------------------------------------------------------ TURN and STUN
TURN = ['turn1.talkchief.io', 'turn2.talkchief.io', 'turn3.talkchief.io']
global_config = shard_env['GLOBAL_CONFIG'].replace('\\n', '\n')
entries = [dict(re.findall(r'(\w+) = ("[^"]*"|\w+)', e)) for e in re.findall(r'\{([^{}]*)\}', global_config)]
entries = [dict((k, v.strip('"')) for k, v in e.items()) for e in entries]
want = set()
for host in TURN:
    want |= {('stun', host, '3478', 'udp'), ('turn', host, '3478', 'udp'), ('turn', host, '3478', 'tcp'), ('turns', host, '443', 'tcp')}
have = {(e.get('type'), e.get('host'), e.get('port'), e.get('transport')) for e in entries}
check(have == want, 'Prosody external_services: stun 3478, turn 3478 UDP+TCP and turns 443 on each of turn1/2/3')
check(all(e.get('secret') == 'true' and 'username' not in e and 'password' not in e for e in entries if e['type'] != 'stun'),
      'TURN credentials are time-limited from the shared secret (secret = true), no static user or password')
check(shard_env['TURN_HOST'].split(',') == TURN and shard_env['TURNS_HOST'].split(',') == TURN and shard_env['TURNS_PORT'] == '443',
      'TURN_HOST/TURNS_HOST list the three servers (turns on 443)')
p2p = read('k8s-pods/meet-shard/k8s/config/custom-config.k8s.js')
check(all("stun:%s:3478" % h in p2p for h in TURN), 'peer-to-peer STUN lists turn1/2/3 on 3478')
static = [rel(os.path.join(b, f)) for b, _, fs in os.walk(PODS) for f in fs
          if re.search(r'TURN_(USERNAME|PASSWORD)|static-auth-secret\s*=|external_service_secret\s*=', open(os.path.join(b, f), encoding='utf-8', errors='ignore').read())]
check(not static, 'no static TURN credential in any config%s' % ('' if not static else ': ' + ', '.join(static)))

# ------------------------------------------------------------------ HAProxy and the load balancer
haproxy = find('StatefulSet', 'meet-haproxy')
check(haproxy['spec']['replicas'] == 2 and haproxy['spec']['podManagementPolicy'] == 'Parallel', 'HAProxy: two pods, started in parallel')
terms = pod_spec(haproxy)['affinity']['podAntiAffinity']['requiredDuringSchedulingIgnoredDuringExecution']
check(terms[0]['topologyKey'] == 'kubernetes.io/hostname', 'HAProxy pods on different workers')
pdb = find('PodDisruptionBudget', 'meet-haproxy')
check(pdb['spec']['minAvailable'] == 1 and pdb['spec']['selector']['matchLabels'] == {'app.kubernetes.io/name': 'meet-haproxy'}, 'HAProxy PDB keeps one pod')
peers = find('Service', 'meet-haproxy-peers')
check(peers['spec']['clusterIP'] == 'None' and peers['spec']['publishNotReadyAddresses'] is True, 'headless peers Service publishes starting pods')
lb = find('Service', 'meet-haproxy')
ann = lb['metadata']['annotations']
P = 'load-balancer.hetzner.cloud/'
ports = dict((p['name'], p) for p in lb['spec']['ports'])
check(lb['spec']['type'] == 'LoadBalancer' and ann[P + 'name'] == 'cowork-meet-lb' and ann[P + 'type'] == 'lb11', 'Hetzner LB cowork-meet-lb, type lb11')
# zone1 production (k8s-pods/overlays/cowork/zone1-lb.yaml): the Primary IPs and the private address the nodes'
# Talos firewall allows to the node ports; a Primary IP fixes the LB's location (fsn1, not a network zone).
check(ann.get(P + 'public-net-ipv4') == '165242055' and ann.get(P + 'public-net-ipv6') == '165242066',
      'zone1: cowork-meet-lb on the Primary IPs cowork-meet-lb-ipv4/-ipv6 (165242055/165242066)')
check(ann.get(P + 'private-ipv4') == '10.1.0.181' and ann.get(P + 'location') == 'fsn1' and ann.get(P + 'network-zone') is None,
      'zone1: cowork-meet-lb at 10.1.0.181 on CT-Network1, in fsn1 with its Primary IPs')
check(not any('certificate' in k for k in ann), 'cowork-meet-lb holds no certificate (Meet keeps its own Let\'s Encrypt certificate in HAProxy)')
check(ann[P + 'use-private-ip'] == 'true', 'meet-lb targets the workers over the private network')
check(ann[P + 'protocol'] == 'tcp' and ports['https']['port'] == 443, 'TCP passthrough on 443 (TLS ends in HAProxy)')
check(ann[P + 'health-check-protocol'] == 'http' and ann[P + 'health-check-http-path'] == '/talkchief-haproxy-health'
      and ann[P + 'health-check-interval'] == '5s' and ann[P + 'health-check-retries'] == '2',
      'health check http /talkchief-haproxy-health every 5 s, 2 retries')
check(int(ann[P + 'health-check-port']) == ports['http']['nodePort'], 'health check port is the node port of HAProxy\'s port 80 frontend')
check(not any('sticky' in k or 'cookie' in k for k in ann), 'no load balancer stickiness')
check(lb['spec']['externalTrafficPolicy'] == 'Local', 'externalTrafficPolicy Local: only workers with an HAProxy pod pass the check')
known = set(re.findall(r'`(load-balancer\.hetzner\.cloud/[a-z0-9-]+)`', read('k8s-pods/overlays/hetzner/hcloud-lb-annotations.txt')))
check(set(ann) <= known, 'every annotation name is in the hcloud CCM reference (k8s-pods/overlays/hetzner/hcloud-lb-annotations.txt)')
cfg = read('k8s-pods/meet-haproxy/k8s/haproxy.cfg.template')
check(re.search(r'^\s*timeout tunnel 1h$', cfg, re.M) is not None, 'HAProxy timeout tunnel 1h for XMPP websockets')
check(re.search(r'^\s*timeout client 90s$', cfg, re.M) and re.search(r'^\s*timeout server 90s$', cfg, re.M), 'HAProxy client/server timeouts above the 60 s BOSH poll')
check('hash-type consistent' in cfg and 'balance hash var(txn.shardkey)' in cfg and 'stick-table type string len 256 size 200k expire 12h peers shards' in cfg,
      'rooms by consistent hash of tenant and room, peered stick table (feat/ha-shards)')
check('HPO' in cfg and '%HU' not in cfg and '%r' not in cfg and '%HQ' not in cfg, 'the log has the path only, never the query string (JWT)')
servers = re.findall(r'^\s*server (meet-shard-\d) (\S+) id (\d+)$', cfg, re.M)
check(sorted(set(servers)) == [('meet-shard-0', 'meet-shard-0.meet.svc.cluster.local:80', '1'), ('meet-shard-1', 'meet-shard-1.meet.svc.cluster.local:80', '2')]
      and len(servers) == 4, 'both backends list the two shard Services with fixed ids')
check(cfg.count('/talkchief-shard-health') >= 3 and cfg.count('uri /http-bind') == 2 and 'inter 2s fall 2' in cfg, 'shard health: Jicofo via web and Prosody BOSH, out after 2 failures in 2 s steps')
check('monitor-uri /talkchief-haproxy-health' in cfg and 'monitor fail if no_shard' in cfg and 'monitor fail if starting' in cfg,
      'LB check fails with no shard and during the 30 s startup grace')
check('acl tc_guest_page path_beg /j/' in cfg
      and 'http-request set-query %[query]&app=1 if tc_guest_page { query -m found } !{ url_param(app) -m found }' in cfg
      and 'http-request set-query app=1 if tc_guest_page !{ query -m found }' in cfg
      and cfg.index('tc_guest_page path_beg') < cfg.index('default_backend shards_web'),
      'TEMPORARY P0 stop-gap: /j/ pages get app=1 (no automatic hand-off to the desktop app) before routing')
check('peer meet-haproxy-0 @PEER0@:8445' in cfg and 'peer meet-haproxy-1 @PEER1@:8445' in cfg, 'HAProxy peers by pod name on 8445')

# ------------------------------------------------------------------ bridges
jvb = find('Deployment', 'meet-jvb')
spec = pod_spec(jvb)
by = dict((c['name'], c) for c in spec['containers'])
jenv = env_of(by['jvb'])
check(spec['hostNetwork'] is True and spec['dnsPolicy'] == 'ClusterFirstWithHostNet', 'JVB: host network with cluster DNS')
check(any(p['containerPort'] == 10000 and p.get('hostPort') == 10000 and p['protocol'] == 'UDP' for p in by['jvb']['ports']), 'JVB: UDP 10000 on the node')
check(spec['nodeSelector'] == {'talkchief.io/pool': 'cowork-jvb'}, 'JVB: only on cowork-jvb nodes')
check({'key': 'talkchief.io/pool', 'operator': 'Equal', 'value': 'cowork-jvb', 'effect': 'NoSchedule'} in spec['tolerations'], 'JVB: tolerates the bridge taint')
terms = spec['affinity']['podAntiAffinity']['requiredDuringSchedulingIgnoredDuringExecution']
check(terms[0]['topologyKey'] == 'kubernetes.io/hostname', 'JVB: one per node (required anti-affinity)')
check(spec['terminationGracePeriodSeconds'] >= 10800, 'JVB: termination grace at least 3 h')
check('drained' in ' '.join(by['jvb']['lifecycle']['preStop']['exec']['command'])
      and by['sidecar']['lifecycle']['preStop']['exec']['command'][-1] == 'drain', 'JVB preStop waits for the sidecar\'s drain and graceful shutdown')
sidecar_src = read('k8s-pods/meet-jvb/k8s/jvb_sidecar.py')
check("'/colibri/drain/enable'" in sidecar_src and "{'graceful-shutdown': 'true'}" in sidecar_src and "'/colibri/shutdown'" in sidecar_src,
      'drain: enable drain, then POST /colibri/shutdown {"graceful-shutdown":"true"}')
check(jenv['JVB_DISABLE_STUN']['value'] == '1' and jenv['XMPP_SERVER']['value'] == 'meet-shard-0.meet.svc.cluster.local,meet-shard-1.meet.svc.cluster.local',
      'JVB: STUN off, registers with both shards\' Prosody')
check(jenv['COLIBRI_REST_ENABLED']['value'] == 'true' and jenv['SHUTDOWN_REST_ENABLED']['value'] == 'true'
      and 'private.host = 127.0.0.1' in read('k8s-pods/meet-jvb/k8s/custom-jvb.conf'), 'JVB: colibri and shutdown REST on, on loopback only')
check('JVB_ADVERTISE_IPS="$(cat /shared/advertise-ip)"' in by['jvb']['command'][-1] and spec['initContainers'][0]['command'][-1] == 'advertise'
      and "169.254.169.254/hetzner/v1/metadata/public-ipv4" in sidecar_src, 'JVB_ADVERTISE_IPS from the Hetzner metadata service at start')
check(by['jvb']['resources'] == {'requests': {'cpu': '1500m', 'memory': '2560Mi'}, 'limits': {'memory': '3Gi'}},
      'JVB sized for a CPX22 bridge node: requests 1.5 CPU / 2.5 GiB, memory limit 3 GiB, no CPU limit')
check(jenv['VIDEOBRIDGE_MAX_MEMORY']['value'] == '1536m', 'JVB Java heap 1536m')

# ------------------------------------------------------------------ bridge relay (Octo): prepared, off, one toggle
relay = env_file('k8s-pods/meet-namespace/k8s/relay.env')
check(relay == {'ENABLE_OCTO': 'false', 'JVB_OCTO_REGION': 'eu', 'JICOFO_OCTO_REGION': 'eu',
                'OCTO_BRIDGE_SELECTION_STRATEGY': 'IntraRegionBridgeSelectionStrategy'},
      'relay settings: off, region eu, IntraRegionBridgeSelectionStrategy')
check(MERGED.get('meet-relay') == {'ENABLE_OCTO': 'false'}, 'the cowork overlay holds the one relay toggle, off')
check(any(e.get('configMapRef', {}).get('name') == 'meet-relay' for e in by['jvb']['envFrom'])
      and jenv['JVB_OCTO_RELAY_ID']['valueFrom']['fieldRef']['fieldPath'] == 'metadata.name' and 'ENABLE_OCTO' not in jenv,
      'bridges read the relay toggle from meet-relay; relay id is the pod name')
check(all(any(e.get('configMapRef', {}).get('name') == 'meet-relay' for e in c['envFrom'])
          for sh in (shard0, shard1) for c in pod_spec(sh)['containers'] if c['name'] == 'jicofo'),
      'both shards\' Jicofo read the relay settings from meet-relay')
check(spec['automountServiceAccountToken'] is False
      and not any(m['name'] == 'sa-token' for m in by['jvb']['volumeMounts'])
      and any(m['name'] == 'sa-token' for m in by['sidecar']['volumeMounts']), 'the API token is mounted into the sidecar only')
check(jvb['spec']['template']['metadata']['annotations']['prometheus.io/port'] == '9888', 'JVB /metrics scraped through the sidecar on 9888')
role = find('Role', 'meet-jvb-deletion-cost')
check(role['rules'] == [{'apiGroups': [''], 'resources': ['pods'], 'verbs': ['get', 'list', 'patch']}],
      'sidecar Role: get, list (the other bridges\' sites) and patch pods only')
vap = find('ValidatingAdmissionPolicy', 'meet-jvb-own-pod-only')
rules = str(vap['spec']['validations'])
check("authentication.kubernetes.io/pod-name" in rules and "k != 'controller.kubernetes.io/pod-deletion-cost' && k != 'talkchief.io/bridge-site'" in rules
      and 'object.spec == oldObject.spec' in rules, 'admission policy: own pod only, deletion-cost and bridge-site annotations only')

# KEDA is a separate kustomization (k8s-pods/meet-jvb/keda) the cowork overlay leaves out until its Prometheus
# address exists: Argo CD applies the overlay with auto-sync and would otherwise create a ScaledObject with
# placeholder triggers that owns meet-jvb's replicas (adoption diff, 2026-11-26).
check(not any(o['kind'] == 'ScaledObject' for _, o in OBJECTS), 'the cowork overlay renders no ScaledObject while KEDA has no Prometheus address')
check('scaledobject.yaml' not in read('k8s-pods/meet-jvb/k8s/kustomization.yaml')
      and load('k8s-pods/meet-jvb/keda/kustomization.yaml')[0]['resources'] == ['scaledobject.yaml'],
      'the ScaledObject lives in k8s-pods/meet-jvb/keda, not in the meet-jvb base')
check(find('Deployment', 'meet-jvb')['spec']['replicas'] == 2, "without KEDA the bridges run the Deployment's own 2 replicas")
so = load('k8s-pods/meet-jvb/keda/scaledobject.yaml')[0]
check(so['kind'] == 'ScaledObject' and so['metadata']['name'] == 'meet-jvb', 'k8s-pods/meet-jvb/keda holds ScaledObject meet-jvb')
triggers = dict((t['name'], t) for t in so['spec']['triggers'])
check(so['spec']['minReplicaCount'] == 2 and so['spec']['maxReplicaCount'] == 4, 'KEDA: min 2, max 4 bridges')
check(triggers['stress']['metadata']['threshold'] == '0.5' and 'avg_over_time(jitsi_jvb_stress{' in triggers['stress']['metadata']['query']
      and '[2m]' in triggers['stress']['metadata']['query'], 'KEDA: stress threshold 0.5 over 2 min')
check('>= bool 0.2' in triggers['stress']['metadata']['query'] and '[30m:1m]' in triggers['stress']['metadata']['query'], 'KEDA: shrink only after 30 min below 0.2')
check(triggers['participants']['metadata']['threshold'] == '18', 'KEDA: one more bridge above 18 participants per bridge')
behavior = so['spec']['advanced']['horizontalPodAutoscalerConfig']['behavior']
check(behavior['scaleUp']['stabilizationWindowSeconds'] == 120 and behavior['scaleDown']['stabilizationWindowSeconds'] == 1800
      and behavior['scaleDown']['policies'] == [{'type': 'Pods', 'value': 1, 'periodSeconds': 900}], 'HPA: up after 2 min, down one at a time after 30 min')
gap('KEDA (k8s-pods/meet-jvb/keda) is not composed by k8s-pods/overlays/cowork until the voip Prometheus endpoint for this cluster exists')

# ------------------------------------------------------------------ Cluster Autoscaler
ca = find('Deployment', 'cluster-autoscaler')
args = pod_spec(ca)['containers'][0]['command']
groups = sorted(a.split('=', 1)[1] for a in args if a.startswith('--nodes='))
check(groups == ['0:2:cpx22:fsn1:cowork-jvb-fsn', '1:2:cpx22:hel1:cowork-jvb-hel', '1:2:cpx22:nbg1:cowork-jvb-nbg'],
      'autoscaler node groups cowork-jvb-hel 1:2, -nbg 1:2, -fsn 0:2, CPX22')
check('--cloud-provider=hetzner' in args and '--balance-similar-node-groups' in args and '--scale-down-unneeded-time=10m' in args,
      'autoscaler: Hetzner provider, balanced groups, scale-down after 10 min')
check(pod_spec(ca)['nodeSelector'] == {'talkchief.io/pool': 'cowork-wk'}, 'autoscaler runs on a worker, never on a bridge node')
caenv = env_of(pod_spec(ca)['containers'][0])
check(all(caenv[k]['valueFrom']['secretKeyRef']['name'] == 'cluster-autoscaler-hcloud' for k in ('HCLOUD_TOKEN', 'HCLOUD_CLUSTER_CONFIG')),
      'HCLOUD token and Talos machine config from a Secret')
check(ca['spec']['replicas'] == 0, 'zone1: the autoscaler has no pod at go-live (owner: fixed bridges first)')
check('value: CT-Network1' in read('k8s-pods/overlays/cowork/kustomization.yaml') and 'value: cowork-bridge-fw' in read('k8s-pods/overlays/cowork/kustomization.yaml'),
      'zone1: autoscaler network CT-Network1 and bridge firewall cowork-bridge-fw, ready for when it is turned on')

# ------------------------------------------------------------------ NetworkPolicies
deny = find('NetworkPolicy', 'default-deny')
check(deny['spec']['podSelector'] == {} and sorted(deny['spec']['policyTypes']) == ['Egress', 'Ingress'] and deny['metadata']['namespace'] == 'meet',
      'default-deny NetworkPolicy in namespace meet')
dns = find('NetworkPolicy', 'allow-dns')
check({p['port'] for r in dns['spec']['egress'] for p in r['ports']} == {53}, 'every pod may use DNS')
policies = dict((o['metadata']['name'], o) for _, o in OBJECTS if o['kind'] == 'NetworkPolicy')
for name in ('meet-shard', 'meet-haproxy', 'meet-asap', 'meet-events'):
    check(name in policies, 'NetworkPolicy for %s' % name)
check(any(p['port'] == 8000 for r in policies['meet-haproxy']['spec']['egress'] for p in r['ports']), 'HAProxy may reach the shards\' web')
check(any(p['port'] == 8065 for r in policies['meet-shard']['spec']['egress'] for p in r['ports'])
      and any(p['port'] == 8065 for r in policies['meet-events']['spec']['egress'] for p in r['ports']), 'shards and the events relay may reach Cowork 8065')
cnp = find('CiliumNetworkPolicy', 'meet-shard-from-bridges')
check(cnp['spec']['ingress'][0]['toPorts'][0]['ports'] == [{'port': '5222', 'protocol': 'TCP'}], 'bridges (node addresses) may reach Prosody 5222 only')

# ------------------------------------------------------------------ health check-in (k8s-pods/meet-health)
health = find('CronJob', 'meet-health')
hjob = health.get('spec', {}).get('jobTemplate', {}).get('spec', {})
hpod = hjob.get('template', {}).get('spec', {})
hcontainer = (hpod.get('containers') or [{}])[0]
check(health.get('spec', {}).get('schedule') == '* * * * *' and health['spec'].get('concurrencyPolicy') == 'Forbid',
      'meet-health: every minute, one run at a time (the Sentry monitor is a 1-minute interval)')
check(hjob.get('backoffLimit') == 0 and 0 < hjob.get('activeDeadlineSeconds', 0) < 60,
      'meet-health: no retry, every run ends within the monitor\'s 1-minute max runtime')
check(DIGEST.match(hcontainer.get('image', '')) is not None and hcontainer['image'].startswith('docker.io/library/python:'),
      'meet-health: upstream python pinned by digest (no image of our own)')
hres = hcontainer.get('resources', {})
check(all(hres.get(k, {}).get(r) for k in ('requests', 'limits') for r in ('cpu', 'memory')), 'meet-health: cpu and memory requests and limits')
check(hpod.get('nodeSelector') == {'talkchief.io/pool': 'cowork-wk'} and hpod.get('automountServiceAccountToken') is False
      and hcontainer.get('securityContext', {}).get('readOnlyRootFilesystem') is True,
      'meet-health: on the workers, no API token, read-only root file system')
henv = env_of(hcontainer)
check(henv.get('SENTRY_DSN', {}).get('valueFrom', {}).get('secretKeyRef') == {'name': 'meet-health-sentry', 'key': 'dsn', 'optional': True},
      'meet-health: the DSN from Secret meet-health-sentry (optional: runs without it send nothing)')
check(henv.get('SENTRY_ENVIRONMENT', {}).get('value') == 'production' and henv.get('HEALTH_MONITOR', {}).get('value') == 'meet-health',
      'meet-health: checks in to monitor meet-health, environment production (the one in error)')
check(henv.get('SHARDS', {}).get('value') == ','.join(sorted(o['metadata']['name'] for _, o in OBJECTS
                                                             if o['kind'] == 'Service' and o['metadata']['name'].startswith('meet-shard-'))),
      'meet-health: SHARDS names every shard Service')
check(hpod.get('volumes', [{}])[0].get('configMap', {}).get('name') == 'meet-health-script'
      and 'meet_health.py' in GENERATED.get('meet-health-script', {}), 'meet-health: script from the generated ConfigMap meet-health-script')
hpol = policies.get('meet-health', {}).get('spec', {})
hegress = dict((r['to'][0].get('podSelector', {}).get('matchLabels', {}).get('app.kubernetes.io/name', 'world'), {p['port'] for p in r['ports']})
               for r in hpol.get('egress', []))
check(hegress == {'meet-haproxy': {8080}, 'meet-shard': {8000}, 'world': {443}},
      'meet-health may reach HAProxy 8080, the shards\' web 8000 and HTTPS outside the private ranges, nothing else')
for target, port in (('meet-haproxy', 8080), ('meet-shard', 8000)):
    pol = policies.get('%s-from-health' % target, {}).get('spec', {})
    check(pol.get('podSelector') == {'matchLabels': {'app.kubernetes.io/name': target}} and pol.get('policyTypes') == ['Ingress']
          and pol.get('ingress') == [{'from': [{'podSelector': {'matchLabels': {'app.kubernetes.io/name': 'meet-health'}}}],
                                      'ports': [{'protocol': 'TCP', 'port': port}]}],
          '%s admits the health pods on %d only (an added policy; its own stays unchanged)' % (target, port))
check('/talkchief-shard-health' in read('k8s-pods/meet-shard/k8s/config/custom-meet.conf')
      and 'monitor-uri /talkchief-haproxy-health' in read('k8s-pods/meet-haproxy/k8s/haproxy.cfg.template'),
      'meet-health: the shard and HAProxy health pages it reads exist')

spec_health = importlib.util.spec_from_file_location('meet_health', os.path.join(PODS, 'meet-health', 'k8s', 'meet_health.py'))
meet_health = importlib.util.module_from_spec(spec_health)
spec_health.loader.exec_module(meet_health)
url = meet_health.checkin_url('https://abc123@o1.ingest.us.sentry.io/4512', 'meet-health', 'production', 'ok')
check(url == 'https://o1.ingest.us.sentry.io/api/4512/cron/meet-health/abc123/?environment=production&status=ok',
      'check-in URL: <host>/api/<project>/cron/<slug>/<public key>/?environment=&status= from the DSN')
check(meet_health.checkin_url('http://k@sentry.local:9000/sub/7', 'meet-health', 'production', 'error')
      == 'http://sentry.local:9000/sub/api/7/cron/meet-health/k/?environment=production&status=error',
      'check-in URL: keeps a port and a path prefix (self-hosted DSN)')
try:
    meet_health.checkin_url('not a dsn', 'meet-health', 'production', 'ok')
    check(False, 'check-in URL: refuses a value that is not a DSN')
except ValueError:
    check(True, 'check-in URL: refuses a value that is not a DSN')

MEET = {'bridges': 2, 'prosody': 200, 'haproxy': 200, 'checkins': []}


class FakeMeet(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, body=b''):
        self.send_response(code)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == '/talkchief-haproxy-health':
            self.reply(MEET['haproxy'])
        elif self.path == '/config.js':
            self.reply(200, b'var config = {};')
        elif self.path == '/http-bind':
            self.reply(MEET['prosody'])
        elif self.path == '/talkchief-shard-health':
            if self.headers.get('X-Talkchief-Shard-Check') != '1':
                self.reply(404)
            else:
                self.reply(200, ('{"bridge_selector": {"operational_bridge_count": %d}}' % MEET['bridges']).encode())
        elif self.path.startswith('/api/4512/cron/meet-health/abc123/'):
            MEET['checkins'].append(self.path.split('?', 1)[1])
            self.reply(202)
        else:
            self.reply(404)


fake = http.server.ThreadingHTTPServer(('127.0.0.1', 0), FakeMeet)
threading.Thread(target=fake.serve_forever, daemon=True).start()
addr = '127.0.0.1:%d' % fake.server_address[1]
meet_health.RETRY_DELAY = 0
fake_env = {'SENTRY_DSN': 'http://abc123@%s/4512' % addr, 'SHARDS': '%s,%s' % (addr, addr), 'HAPROXY': addr,
            'EXPECTED_BRIDGES': '2', 'PROBE_TIMEOUT': '3'}
names = list(meet_health.build_checks(['meet-shard-0', 'meet-shard-1'], 'meet-haproxy', 1, 2))
check(names == ['meet-haproxy'] + ['meet-shard-%d-%s' % (n, c) for n in (0, 1) for c in ('web', 'prosody', 'jicofo')],
      'meet-health checks: HAProxy, then each shard\'s web, Prosody and Jicofo')
check(meet_health.main(fake_env) == 0 and MEET['checkins'][-1] == 'environment=production&status=ok',
      'meet-health: everything answers -> one check-in ok, exit 0')
MEET['bridges'] = 1
check(meet_health.main(fake_env) == 0 and MEET['checkins'][-1] == 'environment=production&status=ok',
      'meet-health: one bridge of two is logged, still ok')
for key, bad_value, what in (('bridges', 0, 'Jicofo sees no video bridge'), ('prosody', 502, 'Prosody down (BOSH 502)'),
                             ('haproxy', 503, 'HAProxy reaches no shard')):
    before = MEET[key]
    MEET[key] = bad_value
    count = len(MEET['checkins'])
    check(meet_health.main(fake_env) == 1 and len(MEET['checkins']) == count + 1 and MEET['checkins'][-1] == 'environment=production&status=error',
          'meet-health: %s -> one check-in error, exit 1' % what)
    MEET[key] = before
count = len(MEET['checkins'])
check(meet_health.main(dict(fake_env, SENTRY_DSN='')) == 0 and len(MEET['checkins']) == count,
      'meet-health: without the Secret it checks and sends nothing')
check(meet_health.main(dict(fake_env, SHARDS='127.0.0.1:1', PROBE_TIMEOUT='1')) == 1 and MEET['checkins'][-1].endswith('status=error'),
      'meet-health: a shard that does not answer -> error')
fake.shutdown()

# ------------------------------------------------------------------ alert rules
rules_cm = GENERATED['meet-prometheus-rules']
rules = yaml.safe_load(open(rules_cm['meet.yml'], encoding='utf-8'))['groups'][0]['rules']
by_name = dict((r['alert'], r) for r in rules)
check(set(by_name) == {'MeetShardDown', 'JvbStressHigh', 'JvbPoolAtMax', 'JvbPoolBelowMin', 'JvbCpuSteal'}, 'five Meet alerts')
kust = load('k8s-pods/meet-namespace/k8s/kustomization.yaml')[0]
check([g for g in kust['configMapGenerator'] if g['name'] == 'meet-prometheus-rules'][0]['options']['labels'] == {'talkchief.io/prometheus-rules': 'true'}, 'rules ConfigMap labelled talkchief.io/prometheus-rules')
steal = by_name['JvbCpuSteal']
check('mode="steal"' in steal['expr'] and '> 0.05' in steal['expr'] and 'cowork-jvb' in steal['expr'] and steal['for'] == '10m',
      'JvbCpuSteal: node CPU steal above 5 % for 10 min on cowork-jvb nodes')
check('> 0.8' in by_name['JvbStressHigh']['expr'] and by_name['JvbStressHigh']['for'] == '5m', 'JvbStressHigh: average stress above 0.8 for 5 min')
check(by_name['JvbPoolAtMax']['for'] == '15m' and by_name['MeetShardDown']['for'] == '2m', 'JvbPoolAtMax 15 min, MeetShardDown 2 min')
check('< 2' in by_name['JvbPoolBelowMin']['expr'] and 'zone' in by_name['JvbPoolBelowMin']['expr'], 'JvbPoolBelowMin: fewer than two bridges or one site')

# ------------------------------------------------------------------ no secrets in Git
SECRET_PATTERNS = [
    re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----'),
    re.compile(r'(?<!sha256:)(?<![0-9a-fA-F])[0-9a-f]{40,}(?![0-9a-f])'),
    re.compile(r'(?i)(password|secret|token)\s*[:=]\s*["\']?(?!CHANGE_ME)[A-Za-z0-9+/_\-]{16,}'),
    re.compile(r'ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}'),
]
leaks = []
for base, _, files in os.walk(PODS):
    for name in files:
        path = os.path.join(base, name)
        text = open(path, encoding='utf-8', errors='ignore').read()
        if name == 'secret.example.yaml':
            for doc in yaml.safe_load_all(text):
                values = list((doc.get('stringData') or {}).values())
                if not values or not all('CHANGE_ME' in v for v in values):
                    leaks.append('%s: a non-placeholder value' % rel(path))
            continue
        for pattern in SECRET_PATTERNS:
            for match in pattern.finditer(text):
                before = text[max(0, match.start() - 7):match.start()]
                if before == 'commit ' or before.endswith('blob/'):
                    continue  # a public Git commit id
                leaks.append('%s: %s' % (rel(path), match.group(0)[:24]))
check(not leaks, 'no secret-looking value outside secret.example.yaml, which holds CHANGE_ME only%s' % ''.join('\n  ' + l for l in leaks))

# ------------------------------------------------------------------ sidecar, against a stand-in bridge
spec_mod = importlib.util.spec_from_file_location('jvb_sidecar', os.path.join(PODS, 'meet-jvb', 'k8s', 'jvb_sidecar.py'))
sidecar = importlib.util.module_from_spec(spec_mod)
spec_mod.loader.exec_module(sidecar)
check(sidecar.public_ipv4('95.216.1.2\n') == '95.216.1.2', 'advertise: a public IPv4 is accepted')
for wrong in ('10.0.0.5', '169.254.169.254', 'not-an-ip'):
    try:
        sidecar.public_ipv4(wrong)
        check(False, 'advertise: %s is refused' % wrong)
    except ValueError:
        check(True, 'advertise: %s is refused' % wrong)
check(sidecar.deletion_cost_patch(7) == {'metadata': {'annotations': {'controller.kubernetes.io/pod-deletion-cost': '7'}}},
      'deletion cost patch sets only the annotation, as a string')

check(sidecar.site_of('hel1-dc2') == 'hel1' and sidecar.site_of('fsn1-dc14\n') == 'fsn1' and sidecar.site_of('nbg1') == 'nbg1',
      'site: the metadata availability zone gives the site (hel1-dc2 -> hel1)')
check(sidecar.site_of('') == '' and sidecar.site_of('<html>') == '' and sidecar.site_of('hel1-dc2; rm') == '', 'site: anything else gives no site')
check(sidecar.site_patch('nbg1') == {'metadata': {'annotations': {'talkchief.io/bridge-site': 'nbg1'}}}, 'site patch sets only the site annotation')


def bridge(name, site, deleting=False):
    meta = {'name': name, 'annotations': {'talkchief.io/bridge-site': site} if site else {}}
    if deleting:
        meta['deletionTimestamp'] = '2026-11-25T03:09:22Z'
    return {'metadata': meta}


pods = [bridge('a', 'hel1'), bridge('b', 'hel1'), bridge('c', 'nbg1'), bridge('d', 'fsn1')]
check(not sidecar.last_in_site('hel1', 'a', pods) and sidecar.last_in_site('nbg1', 'c', pods), 'last in site: a site with two bridges has no last one')
check(sidecar.last_in_site('hel1', 'a', [bridge('a', 'hel1'), bridge('b', 'hel1', deleting=True)]), 'last in site: a bridge being deleted does not count')
check(not sidecar.last_in_site('', 'a', [bridge('a', '')]), 'last in site: a bridge without a site never counts as a site\'s last')
check(sidecar.last_in_site('fsn1', 'd', [bridge('d', 'fsn1'), bridge('e', '')]), 'last in site: a bridge not yet marked does not count')
check(sidecar.deletion_cost(7, False) == 7 and sidecar.deletion_cost(0, True) == sidecar.SITE_BONUS >= 10 ** 6, 'deletion cost: participants, plus the bonus for a site\'s last bridge')


def scale_in(layout, replicas):
    """The ReplicaSet's choice on scale-in for running, ready pods: lowest pod-deletion-cost first
    (each sidecar's cost from the pods that are still there)."""
    layout = dict(layout)
    while len(layout) > replicas:
        live = [bridge(n, s) for n, (s, _) in layout.items()]
        cost = dict((n, sidecar.deletion_cost(p, sidecar.last_in_site(s, n, live))) for n, (s, p) in layout.items())
        del layout[min(sorted(cost), key=lambda n: cost[n])]
    return sorted(s for s, _ in layout.values())


# M3 (test cluster 2026-11-25): four bridges, two in hel1; the fsn1 and nbg1 bridges emptied first.
m3 = {'hel-a': ('hel1', 4), 'hel-b': ('hel1', 8), 'nbg-a': ('nbg1', 0), 'fsn-a': ('fsn1', 0)}
check(scale_in(m3, 2) in (['fsn1', 'hel1'], ['hel1', 'nbg1'], ['fsn1', 'nbg1']), 'scale-in 4 -> 2 of M3\'s layout leaves bridges in two sites (L18)')
by_participants_only = sorted(m3, key=lambda n: m3[n][1])[2:]
check(sorted(m3[n][0] for n in by_participants_only) == ['hel1', 'hel1'], 'without the site bonus the same scale-in leaves both bridges in hel1 (the L18 failure)')
import itertools
spread = all(len(set(scale_in(dict(zip('abcd', zip(sites, counts))), 2))) == 2
             for sites in itertools.product(('hel1', 'nbg1', 'fsn1'), repeat=4) if len(set(sites)) >= 2
             for counts in itertools.product((0, 3, 9), repeat=4))
check(spread, 'scale-in to 2 from any 4-bridge layout over two or more sites keeps two sites, whatever the participants')
check(scale_in({'a': ('hel1', 9), 'b': ('nbg1', 0), 'c': ('nbg1', 5)}, 2) == ['hel1', 'nbg1'], 'scale-in 3 -> 2 takes the emptier bridge of the site that keeps one')

ADVERTISE = {'/public-ipv4': b'95.216.1.2', '/availability-zone': b'hel1-dc2'}


class FakeMetadata(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        body = ADVERTISE.get(self.path)
        self.send_response(200 if body is not None else 404)
        self.send_header('Content-Length', str(len(body or b'')))
        self.end_headers()
        self.wfile.write(body or b'')


meta_server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), FakeMetadata)
threading.Thread(target=meta_server.serve_forever, daemon=True).start()
with tempfile.TemporaryDirectory() as shared, tempfile.TemporaryDirectory() as config:
    base = 'http://127.0.0.1:%d' % meta_server.server_address[1]
    sidecar.METADATA_URL, sidecar.ZONE_URL, sidecar.SHARED = base + '/public-ipv4', base + '/availability-zone', shared
    conf = os.path.join(config, 'src.conf')
    open(conf, 'w').write('x')
    os.environ['CUSTOM_JVB_CONF'], os.environ['JVB_CONFIG_DIR'] = conf, config
    sidecar.advertise()
    check(open(os.path.join(shared, 'advertise-ip')).read() == '95.216.1.2' and open(os.path.join(shared, 'site')).read() == 'hel1',
          'advertise: writes the public IPv4 and the site from the metadata service')
    sidecar.ZONE_URL = base + '/missing'
    sidecar.advertise()
    check(open(os.path.join(shared, 'site')).read() == '', 'advertise: an unreadable site does not stop the bridge (empty site)')
meta_server.shutdown()

CALLS = []
STATE = {'participants': 3, 'conferences': 1}


class FakeBridge(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, body=b'{}'):
        self.send_response(code)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        CALLS.append(('GET', self.path))
        if self.path == '/colibri/stats':
            # Participants leave while the bridge is drained; conferences end after shutdown.
            if any(c == ('POST', '/colibri/drain/enable') for c in CALLS):
                STATE['participants'] = max(0, STATE['participants'] - 1)
            if any(c[1] == '/colibri/shutdown' for c in CALLS):
                STATE['conferences'] = 0
            self.reply(200, ('{"participants": %d, "conferences": %d}' % (STATE['participants'], STATE['conferences'])).encode())
        else:
            self.reply(404)

    def do_POST(self):
        length = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(length).decode()
        CALLS.append(('POST', self.path) if self.path != '/colibri/shutdown' else ('POST', self.path, body))
        self.reply(200)


server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), FakeBridge)
threading.Thread(target=server.serve_forever, daemon=True).start()
with tempfile.TemporaryDirectory() as shared:
    sidecar.COLIBRI = 'http://127.0.0.1:%d' % server.server_address[1]
    sidecar.SHARED = shared
    sidecar.drain(deadline_seconds=60, poll=0, sleep=lambda _: None)
    posts = [c for c in CALLS if c[0] == 'POST']
    check(posts == [('POST', '/colibri/drain/enable'), ('POST', '/colibri/shutdown', '{"graceful-shutdown": "true"}')],
          'drain: drain first, graceful shutdown only after the last participant left')
    check(STATE['participants'] == 0 and os.path.isfile(os.path.join(shared, 'drained')), 'drain: writes the file the jvb preStop waits for')
    CALLS.clear()
    sidecar.COLIBRI = 'http://127.0.0.1:1'
    os.remove(os.path.join(shared, 'drained'))
    sidecar.drain(deadline_seconds=5, poll=0, sleep=lambda _: None)
    check(os.path.isfile(os.path.join(shared, 'drained')), 'drain: a bridge that no longer answers counts as drained')
server.shutdown()

# ------------------------------------------------------------------ result
print()
print('Known gaps (%d):' % len(GAPS))
for item in GAPS:
    print('  - ' + item)
if FAILURES:
    print('\n%d FAILED' % len(FAILURES))
    sys.exit(1)
print('\nALL PASSED')
