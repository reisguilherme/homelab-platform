import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { spawnSync } from 'node:child_process';

const read = name => readFileSync(new URL('../' + name, import.meta.url), 'utf8').replaceAll('\r', '');
const image = read('infrastructure/hub/compose.yaml').match(/image: (grafana\/alloy:v[\d.]+@sha256:[0-9a-f]{64})/)?.[1];
const hub = () => read('infrastructure/hub/observability/hub.alloy');
const node = () => read('kubernetes/platform/observability/k3s.alloy');

test('both collectors pin the same Alloy index and use durable offsets', () => {
  assert.ok(image, 'missing immutable Hub image');
  const ds = read('kubernetes/platform/observability/alloy.yaml');
  assert.ok(ds.includes('image: ' + image));
  assert.match(ds, /type: Directory\b/);
  assert.match(ds, /path: \/var\/lib\/homelab-alloy/);
  assert.doesNotMatch(ds, /emptyDir|nodes\/proxy|privileged: true|DAC_READ_SEARCH/);
  for (const config of [hub(), node()]) {
    assert.match(config, /legacy_positions_file/);
    assert.match(config, /_COMM=sshd _COMM=sshd-session/);
    assert.doesNotMatch(config, /tail_from_end\s*=\s*true/);
  }
});

function offline(script) {
  const result = spawnSync('docker', ['run', '--rm', '-i', '--network', 'none', '--entrypoint', '/bin/bash', image, '-eu'],
    { input: script, encoding: 'utf8', timeout: 45000 });
  assert.ifError(result.error);
  assert.equal(result.status, 0, result.stderr + result.stdout);
  return result.stdout + result.stderr;
}

test('production graphs validate with the deployed binary', () => {
  for (const config of [hub(), node()]) {
    offline("cat >/tmp/config.alloy <<'EOF'\n" + config + "\nEOF\nalloy validate /tmp/config.alloy\n");
  }
});

// Run the actual production processing stages without a network or production log files.
test('offset import, restart, CRI, SSO audit, SSH and Authelia sanitization', () => {
  function block(source, name) {
    const start = source.indexOf(name + ' {');
    assert.notEqual(start, -1, name);
    return source.slice(start, source.indexOf('\n}', start) + 2).replaceAll('loki.write.hub.receiver', 'loki.echo.out.receiver');
  }
  const graph = ['loki.echo "out" {}',
    ...['loki.process "audit"', 'loki.process "ssh"', 'loki.relabel "ssh"', 'loki.process "containers"', 'loki.process "redact"'].map(n => block(hub(), n)),
    block(node(), 'loki.process "pods"')];
  assert.equal(block(hub(), 'loki.process "redact"'), block(node(), 'loki.process "redact"'));
  const inputs = {
    ssh: ['Accepted publickey for alice from 192.168.1.5 port 5233 ssh2: NEVER_PRINT', 'other ssh event NEVER_PRINT'],
    pods: ['2026-12-14T12:00:00.000Z stdout F pod_seen password=NEVER_PRINT'],
    audit: ['{"timestamp":"2026-12-14T12:00:00Z","action":"login_ok","target":"dashboard"}'],
    containers: [JSON.stringify({ level:'error', msg:"Access to 'https://homelab.greis.dev.br/?token=NEVER_PRINT' is forbidden to user 'alice'", remote_ip:'192.168.1.9' }), 'invalid NEVER_PRINT'],
    redact: ['{"RequestPath":"/query?api_key=NEVER_PRINT&x=1","Authorization":"Bearer NEVER_PRINT","Duration":13}', 'Bearer NEVER_PRINT']
  };
  const init = ['mkdir /tmp/test', "printf 'positions:\\n  /tmp/test/redact: \"8\"\\n' >/tmp/old.yml"];
  for (const [name, lines] of Object.entries(inputs)) {
    if (name === 'redact') lines.unshift('SKIP_ME');
    init.push("cat >/tmp/test/"+name+" <<'LOG'\n"+lines.join('\n')+'\nLOG');
    graph.push('loki.source.file "' + name + '" {\n  targets = [{__path__ = "/tmp/test/' + name + '", container = "hub-authelia"}]\n  legacy_positions_file = "/tmp/old.yml"\n  forward_to = [loki.process.'+name+'.receiver]\n}');
  }
  const run = 'timeout -s TERM 4 alloy run --disable-reporting --storage.path=/tmp/state /tmp/fixture.alloy || test $? -eq 124';
  const out = offline([...init, "cat >/tmp/fixture.alloy <<'EOF'", ...graph, 'EOF', run,
    'echo after_restart >> /tmp/test/redact', run, ''].join('\n'));
  assert.doesNotMatch(out, /SKIP_ME|NEVER_PRINT|level=error/);
  for (const value of ['after_restart', 'ssh-auth', 'sshd_event', 'pod_seen', 'stdout', 'login_ok', 'homelab.greis.dev.br', 'alice', 'LAN', 'REDACTED', 'Duration']) {
    assert.ok(out.includes(value), value + ' missing: ' + out.slice(-1300));
  }
  assert.equal(out.split('pod_seen').length, 2, 'read the original line exactly once');
});
