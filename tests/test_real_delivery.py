"""M4 end-to-end check with real HTTP, Raft and M2's unchanged cache.

The origin is a test-only HTTP fixture, not M1's publisher/origin deployment.
Three edge processes run on loopback; this does not claim three separate VMs.
"""

from collections import Counter
from contextlib import ExitStack
from functools import partial
from hashlib import sha256
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from socket import socket
import struct
import subprocess
import sys
from threading import Lock, Thread
from time import monotonic, sleep
import zlib

import httpx
import pytest

from edge.cache import ImageCache
from scripts.evaluate import evaluate


def png(rgb):
    """Create an actual one-pixel PNG using only the standard library."""
    def chunk(kind, data):
        return struct.pack('!I', len(data)) + kind + data + struct.pack('!I', zlib.crc32(kind + data))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('!2I5B', 1, 1, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(b'\0' + bytes(rgb))) + chunk(b'IEND', b''))


def eventually(check, description):
    deadline = monotonic() + 30
    while monotonic() < deadline:
        try:
            result = check()
            if result:
                return result
        except httpx.HTTPError:
            pass
        sleep(0.05)
    raise AssertionError(description)


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


@pytest.mark.skipif(not hasattr(ImageCache, 'from_config'), reason='The old base has only M2 stubs; run this check against current main plus M4.')
def test_real_origin_peer_local_delivery_and_evaluation(tmp_path):
    project = Path(__file__).resolve().parents[1]
    origin_dir = tmp_path / 'origin'
    origin_dir.mkdir()
    requests = Counter()
    guard = Lock()

    class Origin(SimpleHTTPRequestHandler):
        def do_GET(self):
            with guard:
                requests[self.path] += 1
            super().do_GET()

        def log_message(self, *args):
            pass

    def fetch_count(path):
        with guard:
            return requests[path]

    with ExitStack() as stack:
        server = ThreadingHTTPServer(('127.0.0.1', 0), partial(Origin, directory=str(origin_dir)))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        stack.callback(thread.join, 5)
        stack.callback(server.server_close)
        stack.callback(server.shutdown)
        origin_url = f'http://127.0.0.1:{server.server_port}'
        nodes = {}
        with ExitStack() as reservations:
            for node_id in ('edge-a', 'edge-b', 'edge-c'):
                ports = []
                for _ in range(2):
                    listener = reservations.enter_context(socket())
                    listener.bind(('127.0.0.1', 0))
                    ports.append(listener.getsockname()[1])
                nodes[node_id] = {'http_url': f'http://127.0.0.1:{ports[0]}', 'raft_address': f'127.0.0.1:{ports[1]}'}
        config = tmp_path / 'cluster.json'
        config.write_text(json.dumps({'nodes': nodes, 'origin_base_url': origin_url}), encoding='utf-8')
        logs = []
        for node_id, addresses in nodes.items():
            env = dict(os.environ, NODE_ID=node_id, CLUSTER_CONFIG_PATH=str(config), PYTHONPATH=str(project),
                       NO_PROXY='127.0.0.1,localhost', no_proxy='127.0.0.1,localhost')
            env.pop('RAFT_BIND_ADDRESS', None)
            path = tmp_path / f'{node_id}.log'
            logs.append(path)
            with path.open('w') as log:
                process = subprocess.Popen(
                    [sys.executable, '-m', 'uvicorn', 'edge.main:app', '--host', '127.0.0.1',
                     '--port', addresses['http_url'].rsplit(':', 1)[1], '--workers', '1'],
                    cwd=tmp_path, env=env, stdout=log, stderr=subprocess.STDOUT,
                )
            stack.callback(stop, process)
        client = stack.enter_context(httpx.Client(timeout=3, trust_env=False))

        def leader():
            statuses = [client.get(node['http_url'] + '/admin/status').raise_for_status().json() for node in nodes.values()]
            leaders = [item['node_id'] for item in statuses if item['role'] == 'leader']
            ready = [client.get(node['http_url'] + '/internal/status').raise_for_status().json()['ready'] for node in nodes.values()]
            return leaders[0] if len(leaders) == 1 and all(ready) and all(item['leader_node_id'] == leaders[0] for item in statuses) else None

        try:
            leader_id = eventually(leader, 'Real edge processes did not elect an agreed leader')
            leader_url = nodes[leader_id]['http_url']
            a, b, c = (node['http_url'] for node in nodes.values())

            def stage(image_id, version, rgb):
                data = png(rgb)
                digest = sha256(data).hexdigest()
                key = f'{image_id}/v{version}-{digest}.png'
                path = origin_dir / 'objects' / key
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                assert client.get(origin_url + '/objects/' + key).raise_for_status().content == data
                return {'id': image_id, 'title': 'M4 real HTTP fixture', 'version': version,
                        'content_type': 'image/png', 'size_bytes': len(data), 'sha256': digest, 'origin_key': key}, data, path

            def publish(record, expected, revision):
                response = client.post(leader_url + '/admin/publish', json={**record, 'expected_version': expected})
                assert response.status_code == 200, response.text
                assert response.json()['revision'] == revision
                def converged():
                    states = [client.get(node['http_url'] + '/api/gallery').raise_for_status().json() for node in nodes.values()]
                    return all(state['revision'] == revision and
                               {item['id']: item['version'] for item in state['images']}.get(record['id']) == record['version']
                               for state in states)
                eventually(converged, 'Real HTTP galleries did not converge')

            observations = []
            def image(base, path, data, source):
                response = client.get(base + path)
                assert response.status_code == 200, response.text
                assert response.content == data
                assert response.headers['content-type'] == 'image/png'
                assert response.headers['x-cache-source'] == source
                assert response.headers['x-node-id'] in nodes
                observations.append({'node_id': response.headers['x-node-id'], 'source': source,
                                     'path': path, 'sha256': sha256(response.content).hexdigest()})

            v1, bytes1, _ = stage('m4-image', 1, (28, 86, 64))
            publish(v1, None, 1)
            path1 = '/media/m4-image/v1'
            origin_path1 = '/objects/' + v1['origin_key']
            before = fetch_count(origin_path1)
            image(a, path1, bytes1, 'origin')
            assert fetch_count(origin_path1) == before + 1
            image(a, path1, bytes1, 'local')
            assert fetch_count(origin_path1) == before + 1
            assert client.get(b + '/internal' + path1).status_code == 404
            image(b, path1, bytes1, 'peer')
            image(b, path1, bytes1, 'local')
            assert fetch_count(origin_path1) == before + 1
            assert client.get(c + '/media/m4-image/v2').status_code == 404

            v2, bytes2, _ = stage('m4-image', 2, (195, 116, 42))
            publish(v2, 1, 2)
            assert bytes1 != bytes2
            for node in (a, b, c):
                assert client.get(node + path1).status_code == 404
                assert 'id="gallery"' in client.get(node + '/').raise_for_status().text
            # Exact historical cached bytes are still available only to peers.
            assert client.get(a + '/internal' + path1).raise_for_status().content == bytes1
            path2 = '/media/m4-image/v2'
            image(c, path2, bytes2, 'origin')
            assert client.post(leader_url + '/admin/publish', json={**v2, 'expected_version': 1}).status_code == 409

            unavailable, _, original = stage('m4-unavailable', 1, (12, 20, 28))
            publish(unavailable, None, 3)
            original.rename(original.with_suffix('.offline'))
            missing = client.get(c + '/media/m4-unavailable/v1')
            assert missing.status_code == 503
            assert 'x-cache-source' not in missing.headers
            assert client.get(c + '/internal/media/m4-unavailable/v1').status_code == 404

            report = evaluate(client, [a, b, c], requests=2, image_path=path2)
            assert all(sample['error'] is None for edge in report['edges'] for sample in edge['samples'])
            assert all(edge['cache_hit_ratio_denominator'] == 3 for edge in report['edges'])
            assert all(edge['metrics_delta'] is not None for edge in report['edges'])
            overview = client.get(a + '/admin/overview').raise_for_status().json()
            assert overview['metrics_nodes_observed'] == 3 and not overview['partial']
            assert all(node['metrics']['cache_configured'] is True for node in overview['nodes'])
            assert all(node['metrics']['cache_ready'] is True for node in overview['nodes'])
            assert all(node['metrics']['cache_readiness'] == 'ready' for node in overview['nodes'])
            metrics_a = client.get(a + '/admin/metrics').raise_for_status().json()
            assert metrics_a['origin_fetches'] == 1
            assert metrics_a['origin_requests'] >= 1
            assert 'origin_requests' not in metrics_a['unavailable']
            assert metrics_a['cache_hits'] >= 1
            assert client.get(c + '/admin/metrics').json()['image_failures'] >= 1
            report.update(label='Real HTTP/Raft/M2 cache with test-only origin; three processes, not three VMs',
                          source_observations=observations, dashboard=overview,
                          revision=3, real_cache=True, real_m1_publisher=False, nginx_tested=False)
            (tmp_path / 'real-delivery-evidence.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
        except BaseException:
            for log in logs:
                print(f'\n{log.name}\n{log.read_text(encoding="utf-8", errors="replace")[-5000:]}')
            raise
