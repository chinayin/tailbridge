"""安装器的文件行为；外部系统只在命令边界替换，不连接真实服务。"""

import json
import configparser
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
PROXY_VARIABLES = ('http_proxy', 'https_proxy', 'all_proxy', 'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY')


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue((ROOT / 'install.sh').is_file(), 'root install.sh must exist')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.prefix = self.base / 'root'
        self.templates = self.base / 'files'
        shutil.copytree(ROOT / 'files', self.templates)
        self.bin = self.base / 'bin'
        self.bin.mkdir()
        self.stub('uname', 'print("Linux")')
        self.stub('dpkg', '''
if sys.argv[1] == '--compare-versions':
    left, op, right = sys.argv[2:5]
    assert op == 'ge'
    version = lambda value: tuple(int(part) for part in value.split('.'))
    raise SystemExit(0 if version(left) >= version(right) else 1)
print("arm64")
''')
        self.stub('dpkg-query', '''
package = os.environ.get('TEST_TAILSCALE_PACKAGE', 'installed 1.104.5')
if not package: raise SystemExit(1)
print(package, end='')
''')
        self.stub('apt-get', 'raise SystemExit("unexpected apt-get")')
        self.stub('timeout', 'import subprocess; raise SystemExit(subprocess.call(sys.argv[2:]))')
        self.env = {**os.environ, 'PATH': f'{self.bin}:{os.environ["PATH"]}',
                    'TB_PREFIX': str(self.prefix), 'TB_OFFLINE': '1',
                    'TB_TEMPLATE_DIR': str(self.templates), 'INSTALL_BASE_URL': 'https://install.example.test',
                    'SERVER_URL': 'https://control.example.test',
                    'BASE_DOMAIN': 'tail.example.test', 'ACME_EMAIL': '',
                    'TLS_HOSTNAME': '', 'TLS_CERT_PATH': '/test/cert.pem',
                    'TLS_KEY_PATH': '/test/key.pem', 'DERP_HOSTNAME': 'derp.example.test',
                    'DERP_IPV4': '', 'DERP_PORT': '8443', 'ADVERTISE_EXIT_NODE': '',
                    'DERP_REGION_ID': '910', 'DERP_REGION_CODE': 'ap-east-1',
                    'DERP_REGION_NAME': 'Hong Kong', 'DERP_NODE_NAME': 'tb-derp-hk-01'}
        for name in (*PROXY_VARIABLES, 'no_proxy', 'NO_PROXY', 'PROXY'):
            self.env.pop(name, None)

    def stub(self, name, code):
        path = self.bin / name
        path.write_text(f'#!{sys.executable}\nimport os, sys, json\nfrom pathlib import Path\n{code}\n')
        path.chmod(0o755)

    def run_install(self, *args, role='control', changes=None, expected=0):
        env = {**self.env, **(changes or {})}
        result = subprocess.run(['bash', str(ROOT / 'install.sh'), '--role', role, *args],
                                env=env, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, expected, result.stderr)
        self.assertEqual(result.stdout, '')
        return result

    def config(self, name='config.yaml'):
        return self.prefix / 'etc/headscale' / name

    def test_templates_and_deny_policy(self):
        self.run_install()
        self.assertIn('server_url: "https://control.example.test"', self.config().read_text())
        self.assertIn('base_domain: "tail.example.test"', self.config().read_text())
        self.assertNotIn('${', self.config().read_text())
        self.assertEqual(json.loads(self.config('policy.hujson').read_text()), {'grants': []})
        self.assertIn('urls: []', self.config().read_text())

    def test_environment_named_placeholders_render_required_and_optional_values(self):
        (self.templates / 'config.yaml').write_text('server_url: "${SERVER_URL}"\ndns:\n  base_domain: "${BASE_DOMAIN}"\nacme_email: "${ACME_EMAIL}"\n')
        (self.templates / 'derp.yaml').write_text('hostname: "${DERP_HOSTNAME}"\nipv4: "${DERP_IPV4}"\nderpport: ${DERP_PORT}\n')
        self.run_install()
        self.assertEqual(self.config().read_text(), 'server_url: "https://control.example.test"\ndns:\n  base_domain: "tail.example.test"\nacme_email: ""\n')
        self.assertEqual(self.config('derp.yaml').read_text(), 'hostname: "derp.example.test"\nipv4: ""\nderpport: 8443\n')

    def test_config_overwrite_requires_force_and_same_content_is_idempotent(self):
        self.run_install()
        self.run_install()
        self.config().write_text(self.config().read_text() + '# operator edit\n')
        before = {p.name: p.read_bytes() for p in self.config().parent.iterdir()}
        result = self.run_install(expected=1)
        self.assertIn('--force', result.stderr)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.config().parent.iterdir()})
        self.run_install('--force')
        self.assertNotIn('# operator edit', self.config().read_text())

    def test_rerun_and_force_keep_maintained_policy_and_derp_map(self):
        self.run_install('--headscale-version', '0.29.7')
        self.config('policy.hujson').write_text('{"grants":[{"src":["*"],"dst":["*"],"ip":["*"]}]}')
        self.config('derp.yaml').write_text(self.config('derp.yaml').read_text() + '# second region\n')
        before = {name: self.config(name).read_bytes() for name in ('policy.hujson', 'derp.yaml')}
        for args in ((), ('--force',), ('--force', '--headscale-version', '0.29.8')):
            with self.subTest(args=args):
                result = self.run_install(*args)
                self.assertIn('keeping existing', result.stderr)
                self.assertEqual(before, {name: self.config(name).read_bytes() for name in before})

    def test_control_installs_operations_tool_and_backup_timer(self):
        self.run_install()
        tool = self.prefix / 'usr/local/sbin/tbctl'
        self.assertEqual(tool.read_bytes(), (ROOT / 'files/tbctl').read_bytes())
        self.assertEqual(tool.stat().st_mode & 0o777, 0o755)
        for name in ('tbctl-backup.service', 'tbctl-backup.timer'):
            unit = self.prefix / 'etc/systemd/system' / name
            self.assertEqual(unit.read_bytes(), (ROOT / 'files' / name).read_bytes())
            self.assertEqual(unit.stat().st_mode & 0o777, 0o644)

    def test_derp_region_and_node_render_from_environment(self):
        for identifier, code, label, name in (
                ('900', 'home', 'Home', 'tb-derp-home'),
                ('901', 'work', 'Work', 'tb-derp-work'),
                ('910', 'ap-east-1', '香港 Hong Kong', 'tb-derp-hk-01')):
            with self.subTest(region=code):
                self.config('derp.yaml').unlink(missing_ok=True)
                self.run_install('--force', changes={'DERP_REGION_ID': identifier,
                    'DERP_REGION_CODE': code, 'DERP_REGION_NAME': label, 'DERP_NODE_NAME': name})
                rendered = self.config('derp.yaml').read_text()
                self.assertIn(f'  {identifier}:\n    regionid: {identifier}\n', rendered)
                self.assertEqual(rendered.count(f'regionid: {identifier}\n'), 2)
                self.assertIn(f'regioncode: "{code}"', rendered)
                self.assertIn(f'regionname: "{label}"', rendered)
                self.assertIn(f'name: "{name}"', rendered)
                self.assertNotIn('${', rendered)

    def test_derp_port_defaults_to_https_and_accepts_override(self):
        self.env.pop('DERP_PORT')
        for value, expected in ((None, 443), ('', 443), ('8443', 8443)):
            with self.subTest(value=value):
                self.config('derp.yaml').unlink(missing_ok=True)
                self.run_install('--force', changes={} if value is None else {'DERP_PORT': value})
                self.assertIn(f'derpport: {expected}\n', self.config('derp.yaml').read_text())
        for value in ('0', '65536', 'https'):
            with self.subTest(value=value):
                self.run_install('--force', changes={'DERP_PORT': value}, expected=1)
                self.assertIn('derpport: 8443\n', self.config('derp.yaml').read_text())

    def test_default_derp_port_does_not_overwrite_existing_map(self):
        self.run_install()
        before = self.config('derp.yaml').read_bytes()
        result = self.run_install(changes={'DERP_PORT': ''})
        self.assertIn('keeping existing', result.stderr)
        self.assertEqual(self.config('derp.yaml').read_bytes(), before)

    def test_derp_region_inputs_are_required_before_writing(self):
        for field in ('DERP_REGION_ID', 'DERP_REGION_CODE', 'DERP_REGION_NAME', 'DERP_NODE_NAME'):
            with self.subTest(field=field):
                result = self.run_install(changes={field: ''}, expected=2)
                self.assertIn(field, result.stderr)
                self.assertFalse(self.prefix.exists())

    def test_derp_region_invalid_inputs_are_rejected_before_writing(self):
        cases = [('DERP_REGION_ID', value) for value in ('0', '-1', '0910', '65536', '1e3')]
        cases += [('DERP_REGION_CODE', value) for value in ('HK', 'ap_east_1', '9hk', 'a'*33)]
        cases += [('DERP_NODE_NAME', value) for value in ('../relay', 'UPPER', 'a'*49)]
        cases += [('DERP_REGION_NAME', value) for value in ('   ', 'bad"name', '${SERVER_URL}', 'bad\nname')]
        for field, value in cases:
            with self.subTest(field=field, value=value):
                self.run_install(changes={field: value}, expected=1)
                self.assertFalse(self.prefix.exists())

    def test_derp_region_change_preserves_existing_map_without_force(self):
        self.run_install()
        self.config('derp.yaml').write_text(self.config('derp.yaml').read_text() +
            '  900:\n    regionid: 900\n    regioncode: home\n    regionname: Home\n'
            '    nodes:\n      - name: tb-derp-home\n        regionid: 900\n'
            '        hostname: home.example.test\n        derpport: 443\n'
            '        stunport: 3478\n        canport80: false\n')
        before = {p.name: p.read_bytes() for p in self.config().parent.iterdir()}
        result = self.run_install(changes={'DERP_REGION_NAME': 'Renamed'})
        self.assertIn('keeping existing', result.stderr)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.config().parent.iterdir()})

    def test_force_preserves_all_identity_files(self):
        states = ['var/lib/headscale/db.sqlite', 'var/lib/headscale/noise_private.key',
                  'var/lib/tailscale/tailscaled.state']
        for name in states:
            path = self.prefix / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'existing identity\x00')
            path.chmod(0o600)
        self.run_install('--force')
        for name in states:
            path = self.prefix / name
            self.assertEqual(path.read_bytes(), b'existing identity\x00')
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_last_template_failure_keeps_every_target(self):
        self.run_install()
        before = {p.name: p.read_bytes() for p in self.config().parent.iterdir()}
        (self.templates / 'policy.hujson').write_text('{"grants": [], "${LEFTOVER}": true}')
        self.run_install('--force', changes={'BASE_DOMAIN': 'other.example.test'}, expected=1)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.config().parent.iterdir()})

    def test_invalid_replacements_and_required_inputs(self):
        for value in ('bad|value', 'bad&value', 'bad\\value', 'bad"value', "bad'value", 'bad\nvalue', 'bad\rvalue', '${SERVER_URL}'):
            with self.subTest(value=value):
                self.run_install(changes={'BASE_DOMAIN': value}, expected=1)
                self.assertFalse(self.config().exists())
        self.run_install(changes={'SERVER_URL': ''}, expected=2)

    def test_tls_modes_are_mutually_exclusive(self):
        self.run_install(changes={'TLS_HOSTNAME': 'control.example.test',
                                  'ACME_EMAIL': 'ops@example.test'}, expected=1)
        self.run_install(changes={'TLS_HOSTNAME': 'control.example.test',
                                  'ACME_EMAIL': 'ops@example.test',
                                  'TLS_CERT_PATH': '', 'TLS_KEY_PATH': ''})
        self.assertIn('control.example.test', self.config().read_text())

    def test_dry_run_resolves_version_overrides_without_side_effects(self):
        result = self.run_install('--dry-run')
        self.assertIn('headscale_0.29.8_linux_arm64.deb', result.stderr)
        result = self.run_install('--dry-run', '--headscale-version', '0.29.7')
        self.assertIn('headscale_0.29.7_linux_arm64.deb', result.stderr)
        self.assertFalse(self.prefix.exists())
        self.assertNotIn('versions.env', result.stderr)
        result = self.run_install('--dry-run', '--tailscale-version', '1.104.6', role='node',
                                  changes={'NODE_HOSTNAME': 'test-node', 'NODE_AUTHKEY': 'secret-value'})
        self.assertIn('pkgs.tailscale.com/stable/<ubuntu|debian> tailscale=1.104.6', result.stderr)
        self.assertNotIn('secret-value', result.stderr)

    def test_go_toolchain_is_managed_by_installer(self):
        result = self.run_install('--dry-run', role='derp', changes={'GO_VERSION': '9.9.9'})
        self.assertIn('go1.27.4.linux-arm64.tar.gz', result.stderr)
        self.run_install('--dry-run', '--go-version', '1.27.3', role='derp', expected=1)

    def test_template_url_defaults_to_repository_and_accepts_override(self):
        self.env.pop('INSTALL_BASE_URL')
        default = 'https://raw.githubusercontent.com/chinayin/tailbridge/main'
        for role in ('control', 'derp'):
            for changes, expected in (({}, default), ({'INSTALL_BASE_URL': ''}, default),
                                      ({'INSTALL_BASE_URL': 'https://mirror.example.test/v1/'},
                                       'https://mirror.example.test/v1')):
                with self.subTest(role=role, changes=changes):
                    result = self.run_install('--dry-run', role=role, changes=changes)
                    self.assertIn(expected + '/files/', result.stderr)
                    self.assertFalse(self.prefix.exists())

    def test_proxy_rejects_invalid_urls_before_writing(self):
        for value in ('127.0.0.1:7890', 'socks5://localhost:7890', 'http://',
                      'http://host/path', 'http://host#fragment', 'http://host\nother',
                      'http://host with spaces'):
            with self.subTest(value=value):
                result = self.run_install('--dry-run', changes={'PROXY': value}, expected=1)
                self.assertIn('PROXY', result.stderr)
                self.assertFalse(self.prefix.exists())

    def test_proxy_rejects_invalid_authorities_without_echoing_credentials(self):
        credential = 'review-user:' + 'review-secret'
        for address in ('http://proxy.test', 'https://[::1]:7890/',
                        'http://' + credential + '@127.0.0.1:7890'):
            result = self.run_install('--dry-run', changes={'PROXY': address})
            self.assertNotIn(credential, result.stderr)
        for authority in ('127.0.0.1:invalid', '127.0.0.1:0', '127.0.0.1:65536',
                          '127.0.0.1:999999999999999999', ':7890', '', 'host:'):
            with self.subTest(authority=authority):
                result = self.run_install('--dry-run', expected=1,
                    changes={'PROXY': 'http://' + credential + '@' + authority})
                self.assertIn('PROXY', result.stderr)
                self.assertNotIn(credential, result.stderr)
                self.assertNotIn('review-secret', result.stderr)
                self.assertFalse(self.prefix.exists())

    def test_curl_failure_does_not_echo_authenticated_proxy(self):
        curl = shutil.which('curl')
        self.assertIsNotNone(curl)
        self.stub('id', 'print("0")')
        self.stub('curl', f'''
args = sys.argv[1:]
args[args.index('--retry') + 1] = '0'
os.execv({curl!r}, [{curl!r}, *args])
''')
        credential = 'review-user:' + 'review-secret'
        result = self.run_install(expected=1, changes={'TB_OFFLINE': '0',
                                 'PROXY': 'http://' + credential + '@[a]:7890'})
        self.assertIn('download failed', result.stderr)
        self.assertNotIn('review-secret', result.stderr)
        self.assertFalse(self.prefix.exists())

    def proxy_runtime(self):
        changes = self.derp_runtime()
        self.stub('curl', '''
import shutil
args=sys.argv[1:]
names=('http_proxy','https_proxy','all_proxy','HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','no_proxy','NO_PROXY')
Path(os.environ['TEST_PROXY_ENV']).write_text(json.dumps({k:os.environ.get(k) for k in names}))
shutil.copyfile(Path(os.environ['TB_TEMPLATE_DIR']) / args[-1].rsplit('/',1)[1], args[args.index('--output')+1])
''')
        return {**changes, 'TEST_PROXY_ENV': str(self.base / 'proxy-env')}

    def test_proxy_applies_to_downloads_without_persisting_or_affecting_service_commands(self):
        changes = self.proxy_runtime()
        self.stub('systemctl', '''
assert not any(os.environ.get(k) for k in ('http_proxy','https_proxy','all_proxy','HTTP_PROXY','HTTPS_PROXY','ALL_PROXY'))
if sys.argv[1]=='is-active': raise SystemExit(3)
''')
        proxy = 'http://127.0.0.1:7890'
        result = self.run_install(role='derp', changes={**changes, 'PROXY': proxy})
        values = json.loads((self.base / 'proxy-env').read_text())
        for name in PROXY_VARIABLES:
            self.assertEqual(values[name], proxy)
        for name in ('no_proxy', 'NO_PROXY'):
            self.assertEqual(values[name], 'localhost,127.0.0.1,::1')
        for path in ('etc/derper/derper.conf', 'etc/systemd/system/derper.service'):
            self.assertNotIn(proxy, (self.prefix / path).read_text())
        self.assertNotIn(proxy, result.stderr)

    def test_proxy_override_and_no_proxy_precedence(self):
        changes = self.proxy_runtime()
        proxy = 'https://proxy.example.test:7890'
        inherited = {name: 'http://old.example.test:8080' for name in PROXY_VARIABLES}
        for bypass, expected in (({'NO_PROXY': 'mirror.test'}, 'mirror.test'),
                                 ({'NO_PROXY': 'ignored.test', 'no_proxy': 'files.test'}, 'files.test')):
            with self.subTest(bypass=bypass):
                self.run_install(role='derp', changes={**changes, **inherited, **bypass, 'PROXY': proxy})
                values = json.loads((self.base / 'proxy-env').read_text())
                self.assertEqual({values[name] for name in PROXY_VARIABLES}, {proxy})
                self.assertEqual(values['no_proxy'], expected)
                self.assertEqual(values['NO_PROXY'], expected)

    def test_empty_or_unset_proxy_preserves_standard_proxy_environment(self):
        changes = self.proxy_runtime()
        inherited = {'http_proxy': 'http://one.example.test:7890',
                     'HTTPS_PROXY': 'http://two.example.test:7890', 'no_proxy': 'files.test'}
        for optional in ({}, {'PROXY': ''}):
            with self.subTest(optional=optional):
                self.run_install(role='derp', changes={**changes, **inherited, **optional})
                values = json.loads((self.base / 'proxy-env').read_text())
                self.assertEqual(values, {name: inherited.get(name) for name in values})

    def test_proxy_reaches_apt_before_curl_is_installed(self):
        for name in ('bash', 'grep', 'mktemp', 'rm'):
            (self.bin / name).symlink_to(shutil.which(name))
        self.stub('id', 'print("0")')
        self.stub('apt-get', '''
with open(os.environ['TEST_APT_ENV'], 'a') as f:
    f.write(json.dumps({'args':sys.argv[1:], 'http_proxy':os.environ.get('http_proxy'),
                       'https_proxy':os.environ.get('https_proxy')})+'\\n')
''')
        calls = self.base / 'apt-env'
        self.run_install(changes={'PATH': str(self.bin), 'TB_OFFLINE': '0',
                                  'PROXY': 'http://127.0.0.1:7890', 'TEST_APT_ENV': str(calls)}, expected=1)
        values = [json.loads(line) for line in calls.read_text().splitlines()]
        self.assertEqual([value['args'] for value in values],
                         [['update'], ['install', '-y', '--no-install-recommends', 'curl', 'ca-certificates']])
        for value in values:
            self.assertEqual(value['http_proxy'], 'http://127.0.0.1:7890')
            self.assertEqual(value['https_proxy'], 'http://127.0.0.1:7890')
        self.assertFalse(self.prefix.exists())

    def test_installer_version_requires_no_role_platform_or_configuration(self):
        self.stub('uname', 'raise SystemExit("version must not inspect the platform")')
        result = subprocess.run(['bash', str(ROOT / 'install.sh'), '--version'],
                                env={**self.env, 'INSTALL_BASE_URL': '', 'SERVER_URL': ''},
                                text=True, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r'^tailbridge-install \d+\.\d+\.\d+\n$')
        self.assertEqual(result.stderr, '')
        self.assertFalse(self.prefix.exists())

    def test_cli_rejects_unknown_and_malformed_versions(self):
        for args in (('--unknown',), ('--headscale-version', ''), ('--tailscale-version', 'latest'),
                     ('--tailscale-version',), ('--', 'unexpected')):
            with self.subTest(args=args):
                self.run_install(*args, expected=1)

    def test_node_without_systemd_does_not_require_authkey(self):
        result = self.run_install(role='node', changes={'DERP_REGION_ID': '', 'DERP_REGION_CODE': '',
            'DERP_REGION_NAME': '', 'DERP_NODE_NAME': ''})
        self.assertIn('registration', result.stderr)
        self.assertFalse((self.prefix / 'var/lib/tailscale/tailscaled.state').exists())

    def test_derp_requires_service_inputs_but_no_map_fields(self):
        for name in ('SERVER_URL', 'DERP_HOSTNAME'):
            with self.subTest(name=name):
                self.run_install('--dry-run', role='derp', changes={name: ''}, expected=2)
                self.assertFalse(self.prefix.exists())
        self.run_install('--dry-run', role='derp', changes={
            'DERP_REGION_ID': '', 'DERP_REGION_CODE': '', 'DERP_REGION_NAME': '', 'DERP_NODE_NAME': ''})
        self.assertFalse(self.prefix.exists())

    def derp_fixture(self):
        certs = self.prefix / 'etc/derper/certs'
        certs.mkdir(parents=True)
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                        '-keyout', str(certs / 'derp.example.test.key'),
                        '-out', str(certs / 'derp.example.test.crt'), '-days', '1',
                        '-subj', '/CN=derp.example.test', '-addext', 'subjectAltName=DNS:derp.example.test'],
                       check=True, capture_output=True)
        return {'DERP_CERT_DIR': str(certs)}

    def derp_runtime(self):
        changes = self.derp_fixture()
        binary = self.prefix / 'usr/local/bin/derper'
        binary.parent.mkdir(parents=True)
        binary.write_text('#!/usr/bin/env bash\nprintf "%s\\n" 1.104.5-ERR-BuildInfo\n')
        binary.chmod(0o755)
        (self.prefix / 'run/systemd/system').mkdir(parents=True)
        self.stub('id', 'print("123" if len(sys.argv)>2 else "0")')
        self.stub('getent', 'print("derper:x:123:")')
        self.stub('chown', 'pass')
        self.stub('chgrp', 'pass')
        self.stub('runuser', 'os.execvp(sys.argv[4], sys.argv[4:])')
        self.stub('systemd-analyze', 'assert sys.argv[1] == "verify"; assert Path(sys.argv[2]).is_file()')
        self.stub('systemctl', '''
with open(os.environ['TEST_SYSTEMCTL'], 'a') as f: f.write(json.dumps(sys.argv[1:])+'\\n')
if sys.argv[1]=='is-active': raise SystemExit(0 if os.environ.get('TEST_ACTIVE')=='1' else 3)
''')
        self.stub('curl', '''
import shutil
args=sys.argv[1:]; url=args[-1]
if '/files/' not in url: raise SystemExit('unexpected binary download')
shutil.copyfile(Path(os.environ['TB_TEMPLATE_DIR']) / url.rsplit('/',1)[1], args[args.index('--output')+1])
''')
        return {**changes, 'TB_OFFLINE': '0', 'TEST_SYSTEMCTL': str(self.base / 'systemctl')}

    def test_derp_service_preserves_identity_and_requires_force_for_changes(self):
        changes = self.derp_fixture()
        directory = Path(changes['DERP_CERT_DIR'])
        changes['DERP_CERT_DIR'] = str(directory.with_name('certs with spaces'))
        directory.rename(changes['DERP_CERT_DIR'])
        identity = self.prefix / 'var/lib/derper/derper.key'
        identity.parent.mkdir(parents=True)
        identity.write_bytes(b'original relay identity')
        unit = self.prefix / 'etc/systemd/system/derper.service'
        self.run_install(role='derp', changes=changes)
        self.assertTrue(unit.is_file(), 'DERP installation must publish a service unit')
        service = configparser.ConfigParser(interpolation=None)
        service.read(unit)
        self.assertEqual(service['Service']['User'], 'derper')
        self.assertEqual(service['Service']['Restart'], 'on-failure')
        self.assertEqual(service['Service']['EnvironmentFile'], '/etc/derper/derper.conf')
        self.assertEqual(service['Install']['WantedBy'], 'multi-user.target')
        args = service['Service']['ExecStart']
        for value in ('${DERP_HOSTNAME}', ':${DERP_PORT}', '-http-port=-1', '-certmode=manual',
                      '-verify-client-url=${SERVER_URL}/verify',
                      '-verify-client-url-fail-open=false', '/var/lib/derper/derper.key'):
            self.assertIn(value, args)
        config = self.prefix / 'etc/derper/derper.conf'
        persisted = subprocess.run(['bash', '-c', '. "$1"; printf "%s\\n" "$SERVER_URL" '
                                   '"$DERP_HOSTNAME" "$DERP_PORT" "$DERP_CERT_DIR"',
                                   'bash', str(config)], env={'PATH': os.environ['PATH']},
                                  text=True, capture_output=True, check=True)
        self.assertEqual(persisted.stdout.splitlines(), ['https://control.example.test',
                         'derp.example.test', '8443', changes['DERP_CERT_DIR']])
        self.assertEqual(config.stat().st_mode & 0o777, 0o644)
        previous_config = config.read_bytes()
        previous = unit.read_bytes()
        self.run_install(role='derp', changes=changes)
        self.assertEqual(unit.read_bytes(), previous)
        self.assertEqual(config.read_bytes(), previous_config)
        self.run_install(role='derp', changes={**changes, 'DERP_PORT': '443'}, expected=1)
        self.assertEqual(unit.read_bytes(), previous)
        self.assertEqual(config.read_bytes(), previous_config)
        self.run_install('--force', role='derp', changes={**changes, 'DERP_PORT': '443'})
        self.assertEqual(unit.read_bytes(), previous)
        self.assertIn('DERP_PORT="443"', config.read_text())
        self.assertEqual(identity.read_bytes(), b'original relay identity')
        self.assertFalse(self.config().exists())

    def test_derp_rejects_unsafe_or_modified_configuration_targets(self):
        changes = self.derp_fixture()
        self.run_install(role='derp', changes=changes)
        targets = [self.prefix / 'etc/derper/derper.conf',
                   self.prefix / 'etc/systemd/system/derper.service']
        original = {p: p.read_bytes() for p in targets}
        for path in targets:
            with self.subTest(path=path):
                path.write_bytes(original[path] + b'\n# local change\n')
                result = self.run_install(role='derp', changes=changes, expected=1)
                self.assertIn('--force', result.stderr)
                self.assertEqual(path.read_bytes(), original[path] + b'\n# local change\n')
                path.unlink()
                path.symlink_to(self.base / 'absent')
                self.run_install('--force', role='derp', changes=changes, expected=1)
                self.assertTrue(path.is_symlink())
                path.unlink()
                path.mkdir()
                self.run_install('--force', role='derp', changes=changes, expected=1)
                self.assertTrue(path.is_dir())
                path.rmdir()
                path.write_bytes(original[path])
                for target in targets:
                    self.assertEqual(target.read_bytes(), original[target])

    def fail_derp_unit_publish(self):
        self.stub('mv', '''
target = Path(sys.argv[-1])
marker = Path(os.environ['TEST_FAILED'])
if target.name == 'derper.service' and not marker.exists():
    marker.touch()
    raise SystemExit(1)
os.execv('/bin/mv', ['/bin/mv', *sys.argv[1:]])
''')
        return {'TEST_FAILED': str(self.base / 'failed')}

    def test_partial_derp_write_restores_configuration_and_permissions(self):
        changes = self.derp_fixture()
        self.run_install(role='derp', changes=changes)
        config = self.prefix / 'etc/derper/derper.conf'
        unit = self.prefix / 'etc/systemd/system/derper.service'
        config.chmod(0o600)
        unit.write_bytes(unit.read_bytes() + b'\n# local unit\n')
        unit.chmod(0o640)
        originals = {p: (p.read_bytes(), p.stat().st_mode & 0o777) for p in (config, unit)}
        self.run_install('--force', role='derp', expected=1,
                         changes={**changes, **self.fail_derp_unit_publish(), 'DERP_PORT': '443'})
        for path, (content, mode) in originals.items():
            self.assertEqual(path.read_bytes(), content)
            self.assertEqual(path.stat().st_mode & 0o777, mode)

    def test_first_derp_write_failure_removes_new_configuration(self):
        changes = {**self.derp_fixture(), **self.fail_derp_unit_publish()}
        self.run_install(role='derp', changes=changes, expected=1)
        self.assertFalse((self.prefix / 'etc/derper/derper.conf').exists())
        self.assertFalse((self.prefix / 'etc/systemd/system/derper.service').exists())

    def test_derp_rejects_missing_wrong_host_and_mismatched_certificates_before_write(self):
        changes = self.derp_fixture()
        certs = Path(changes['DERP_CERT_DIR'])
        key = certs / 'derp.example.test.key'
        original = key.read_bytes()
        key.unlink()
        self.run_install(role='derp', changes=changes, expected=2)
        key.write_bytes(original)
        subprocess.run(['openssl', 'genrsa', '-out', str(key), '2048'], check=True, capture_output=True)
        self.run_install(role='derp', changes=changes, expected=1)
        key.write_bytes(original)
        shutil.copyfile(key, certs / 'wrong.example.test.key')
        shutil.copyfile(certs / 'derp.example.test.crt', certs / 'wrong.example.test.crt')
        self.run_install(role='derp', changes={**changes, 'DERP_HOSTNAME': 'wrong.example.test'}, expected=1)
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                        '-keyout', str(key), '-out', str(certs / 'derp.example.test.crt'),
                        '-days', '1', '-subj', '/CN=derp.example.test'], check=True, capture_output=True)
        self.run_install(role='derp', changes=changes, expected=1)
        self.assertFalse((self.prefix / 'etc/systemd/system/derper.service').exists())
        self.assertFalse((self.prefix / 'usr/local/bin/derper').exists())

    def test_derp_rejects_unit_expansions_and_invalid_ports(self):
        cases = [('SERVER_URL', 'http://control.example.test'), ('SERVER_URL', 'https://a.test/%n'),
                 ('DERP_HOSTNAME', 'example.test -dev'), ('DERP_HOSTNAME', '${PATH}'),
                 ('DERP_CERT_DIR', '/tmp/%n'), ('DERP_CERT_DIR', '/tmp/$HOME'),
                 ('DERP_CERT_DIR', '/tmp/`id`'),
                 ('DERP_CERT_DIR', 'relative'), ('DERP_PORT', '0'), ('DERP_PORT', '65536')]
        for name, value in cases:
            with self.subTest(name=name, value=value):
                self.run_install('--dry-run', role='derp', changes={name: value}, expected=1)
                self.assertFalse(self.prefix.exists())

    def test_derp_rejects_hostname_mismatch_when_openssl_exits_zero(self):
        changes = self.derp_fixture()
        openssl = shutil.which('openssl')
        self.stub('openssl', f'''
if '-checkhost' in sys.argv:
    print('Hostname derp.example.test does NOT match certificate')
    raise SystemExit(0)
os.execv({openssl!r}, [{openssl!r}, *sys.argv[1:]])
''')
        self.run_install(role='derp', changes=changes, expected=1)
        self.assertFalse((self.prefix / 'etc/derper/derper.conf').exists())
        self.assertFalse((self.prefix / 'etc/systemd/system/derper.service').exists())

    def test_derp_rejects_invalid_service_unit_before_publication(self):
        changes = self.derp_runtime()
        self.stub('systemd-analyze', 'raise SystemExit(1)')
        self.run_install(role='derp', changes=changes, expected=1)
        self.assertFalse((self.prefix / 'etc/derper/derper.conf').exists())
        self.assertFalse((self.prefix / 'etc/systemd/system/derper.service').exists())
        self.assertFalse((self.base / 'systemctl').exists())

    def test_derp_enables_service_and_only_restarts_changed_configuration(self):
        changes = self.derp_runtime()
        self.run_install(role='derp', changes=changes)
        calls = self.base / 'systemctl'
        self.assertIn(['enable', '--now', 'derper'], [json.loads(line) for line in calls.read_text().splitlines()])
        calls.unlink()
        self.run_install(role='derp', changes={**changes, 'TEST_ACTIVE': '1'})
        self.assertNotIn(['restart', 'derper'], [json.loads(line) for line in calls.read_text().splitlines()])
        calls.unlink()
        self.run_install('--force', role='derp', changes={**changes, 'TEST_ACTIVE': '1', 'DERP_PORT': '443'})
        self.assertIn(['restart', 'derper'], [json.loads(line) for line in calls.read_text().splitlines()])

    def test_derp_accepts_plain_version_without_rebuilding(self):
        changes = self.derp_runtime()
        (self.prefix / 'usr/local/bin/derper').write_text('#!/usr/bin/env bash\necho 1.104.5\n')
        self.run_install(role='derp', changes=changes)

    def test_templates_only_expand_parameters_for_the_selected_role(self):
        changes = self.derp_fixture()
        self.run_install(role='derp', changes={**changes, 'BASE_DOMAIN': 'ignored|value',
                         'DERP_REGION_NAME': 'ignored|value'})
        self.run_install(changes={'DERP_CERT_DIR': '/ignored|value'})
        self.assertIn('server_url: "https://control.example.test"', self.config().read_text())

    def test_derp_refuses_unreadable_service_certificate_without_replacing_unit(self):
        changes = self.derp_runtime()
        self.run_install(role='derp', changes=changes)
        unit = self.prefix / 'etc/systemd/system/derper.service'
        config = self.prefix / 'etc/derper/derper.conf'
        previous = {p: p.read_bytes() for p in (unit, config)}
        (self.base / 'systemctl').unlink()
        self.stub('runuser', 'raise SystemExit(1)')
        self.run_install('--force', role='derp', changes={**changes, 'DERP_PORT': '443'}, expected=1)
        self.assertEqual({p: p.read_bytes() for p in (unit, config)}, previous)
        self.assertFalse((self.base / 'systemctl').exists())

    def test_empty_existing_identity_is_rejected_before_daemon_start(self):
        state = self.prefix / 'var/lib/tailscale/tailscaled.state'
        state.parent.mkdir(parents=True)
        state.touch()
        self.run_install(role='node', changes={'NODE_HOSTNAME': 'test-node',
                                              'NODE_AUTHKEY': 'unused'}, expected=2)
        self.assertEqual(state.read_bytes(), b'')

    def test_failed_download_does_not_publish_configuration(self):
        self.stub('id', 'print("0")')
        self.stub('curl', 'raise SystemExit(22)')
        self.run_install(changes={'TB_OFFLINE': '0'}, expected=1)
        self.assertFalse(self.config().exists())

    def test_first_registration_uses_private_key_file_after_service_start(self):
        (self.prefix / 'run/systemd/system').mkdir(parents=True)
        self.stub('id', 'print("0")')
        calls = self.base / 'registration.json'
        self.stub('systemctl', 'Path(os.environ["TEST_STARTED"]).touch()')
        self.stub('tailscale', '''
if sys.argv[1] == 'version': print('1.104.5')
elif sys.argv[1] == 'status': print(json.dumps({'BackendState': 'NeedsLogin'}))
elif sys.argv[1] == 'up':
    assert Path(os.environ['TEST_STARTED']).exists()
    arg = next(x for x in sys.argv if x.startswith('--auth-key=file:'))
    key = Path(arg.removeprefix('--auth-key=file:'))
    Path(os.environ['TEST_CALLS']).write_text(json.dumps({'key': key.read_text(),
        'permissions': key.stat().st_mode & 0o777, 'args': sys.argv[1:]}))
''')
        for hostname in ('', 'fresh-node'):
            with self.subTest(hostname=hostname):
                result = self.run_install(role='node', changes={'TB_OFFLINE': '0', 'NODE_HOSTNAME': hostname,
                                         'NODE_AUTHKEY': 'test-secret', 'TEST_STARTED': str(self.base / 'started'),
                                         'TEST_CALLS': str(calls)})
                data = json.loads(calls.read_text())
                self.assertEqual(data['key'], 'test-secret')
                self.assertEqual(data['permissions'], 0o600)
                self.assertIn('--timeout=45s', data['args'])
                self.assertIn('--login-server=https://control.example.test', data['args'])
                hostname_args = [arg for arg in data['args'] if arg.startswith('--hostname=')]
                self.assertEqual(hostname_args, [f'--hostname={hostname}'] if hostname else [])
                self.assertNotIn('test-secret', result.stderr)
        key = self.base / 'node-auth.key'
        key.write_text('file-secret\n')
        result = self.run_install(role='node', changes={'TB_OFFLINE': '0', 'NODE_AUTHKEY_FILE': str(key),
                                 'TEST_STARTED': str(self.base / 'started'), 'TEST_CALLS': str(calls)})
        data = json.loads(calls.read_text())
        self.assertIn(f'--auth-key=file:{key}', data['args'])
        self.assertNotIn('file-secret', result.stderr)

    def test_authkey_sources_are_exclusive_and_file_must_exist(self):
        (self.prefix / 'run/systemd/system').mkdir(parents=True)
        self.stub('id', 'print("0")')
        self.stub('systemctl', 'raise SystemExit("service must not start")')
        key = self.base / 'node-auth.key'
        key.write_text('secret')
        self.run_install(role='node', changes={'NODE_AUTHKEY': 'secret', 'NODE_AUTHKEY_FILE': str(key)}, expected=1)
        for path in (self.base / 'missing.key', self.base):
            with self.subTest(path=path):
                self.run_install(role='node', changes={'TB_OFFLINE': '0', 'NODE_AUTHKEY_FILE': str(path)},
                                 expected=2)

    def test_every_role_requires_an_https_server_origin(self):
        for role in ('control', 'derp', 'node'):
            for value in ('http://control.example.test', 'https://control.example.test/path', 'control.example.test'):
                with self.subTest(role=role, value=value):
                    self.run_install('--dry-run', role=role, changes={'SERVER_URL': value}, expected=1)

    def apt_runtime(self, package, release='ID=ubuntu\nVERSION_CODENAME=resolute\n'):
        (self.prefix / 'etc').mkdir(parents=True, exist_ok=True)
        (self.prefix / 'etc/os-release').write_text(release)
        self.stub('id', 'print("0")')
        self.stub('tailscale', 'print("1.104.5")')
        self.stub('curl', '''
args=sys.argv[1:]; Path(args[args.index('--output')+1]).write_text(args[-1])
''')
        self.stub('sha256sum', '''
digest, path = Path(sys.argv[2]).read_text().strip().split('  ', 1)
raise SystemExit(0 if Path(path).read_text().endswith('.noarmor.gpg') else 1)
''')
        self.stub('apt-get', 'open(os.environ["TEST_APT"], "a").write(json.dumps(sys.argv[1:])+"\\n")')
        return {'TB_OFFLINE': '0', 'TEST_TAILSCALE_PACKAGE': package, 'TEST_APT': str(self.base / 'apt')}

    def test_node_installs_pinned_tailscale_from_official_apt_source(self):
        releases = {'ubuntu resolute': 'ID=ubuntu\nVERSION_CODENAME=resolute\n',
                    'ubuntu stonking': 'ID=ubuntu\nVERSION_CODENAME=stonking\n',
                    'debian trixie': 'ID="debian"\nVERSION_CODENAME="trixie"\n'}
        for package, release in (('', 'ubuntu resolute'), ('deinstall 1.104.5', 'ubuntu stonking'),
                                 ('installed 1.104.2', 'debian trixie')):
            with self.subTest(package=package, release=release):
                (self.base / 'apt').unlink(missing_ok=True)
                shutil.rmtree(self.prefix, ignore_errors=True)
                self.run_install(role='node', changes=self.apt_runtime(package, releases[release]))
                distribution, codename = release.split()
                source = self.prefix / 'etc/apt/sources.list.d/tailscale.list'
                self.assertEqual(source.read_text(), 'deb [signed-by=/usr/share/keyrings/tailscale-archive-keyring.gpg] '
                                 f'https://pkgs.tailscale.com/stable/{distribution} {codename} main\n')
                self.assertTrue((self.prefix / 'usr/share/keyrings/tailscale-archive-keyring.gpg').is_file())
                calls = [json.loads(line) for line in (self.base / 'apt').read_text().splitlines()]
                self.assertEqual(calls[0], ['update'])
                self.assertEqual(calls[1][-1], 'tailscale=1.104.5')
                self.assertIn('Dpkg::Options::=--force-confold', calls[1])

    def test_node_rejects_distributions_without_an_official_apt_source(self):
        for release in ('ID=fedora\nVERSION_CODENAME=\n', 'ID=debian\n'):
            with self.subTest(release=release):
                result = self.run_install(role='node', changes=self.apt_runtime('', release), expected=2)
                self.assertIn('requires Ubuntu or Debian', result.stderr)
                self.assertFalse((self.base / 'apt').exists())

    def test_node_keeps_newer_apt_package_and_rejects_unverified_key(self):
        self.run_install(role='node', changes=self.apt_runtime('installed 1.104.7'))
        self.assertFalse((self.base / 'apt').exists())
        changes = self.apt_runtime('')
        self.stub('curl', 'args=sys.argv[1:]; Path(args[args.index("--output")+1]).write_text("tampered")')
        result = self.run_install(role='node', changes=changes, expected=1)
        self.assertIn('checksum mismatch', result.stderr)
        self.assertFalse((self.base / 'apt').exists())
        self.assertFalse((self.prefix / 'etc/apt/sources.list.d/tailscale.list').exists())

    def test_missing_first_authkey_is_rejected_before_service_start(self):
        (self.prefix / 'run/systemd/system').mkdir(parents=True)
        self.stub('id', 'print("0")')
        self.stub('tailscale', 'print("1.104.5") if sys.argv[1]=="version" else print(json.dumps({"BackendState":"NeedsLogin"}))')
        started = self.base / 'started'
        self.stub('systemctl', 'Path(os.environ["TEST_STARTED"]).touch()')
        self.run_install(role='node', changes={'TB_OFFLINE': '0', 'NODE_HOSTNAME': 'test-node',
                                              'TEST_STARTED': str(started)}, expected=2)
        self.assertFalse(started.exists())

    def test_registration_existing_identity_is_never_replaced(self):
        state = self.prefix / 'var/lib/tailscale/tailscaled.state'
        state.parent.mkdir(parents=True)
        state.write_text('old identity')
        (self.prefix / 'run/systemd/system').mkdir(parents=True)
        self.stub('id', 'print("0")')
        self.stub('systemctl', 'pass')
        calls = self.base / 'calls'
        self.stub('tailscale', '''
if sys.argv[1] == 'version': print('1.104.5')
elif sys.argv[1] == 'status': print(json.dumps({'BackendState': os.environ['TEST_STATE']}))
elif sys.argv[1:] == ['debug', 'prefs']: print(json.dumps({'ControlURL': 'https://control.example.test/'}))
elif sys.argv[1:] == ['up'] and os.environ['TEST_STATE'] == 'Stopped':
    Path(os.environ['TEST_CALLS']).write_text('resumed existing preferences')
else:
    Path(os.environ['TEST_CALLS']).write_text('unexpected authentication')
    raise SystemExit(1)
''')
        for status, expected in (('Running', 0), ('Stopped', 0), ('NeedsLogin', 2)):
            with self.subTest(status=status):
                calls.unlink(missing_ok=True)
                self.run_install('--force', role='node', expected=expected,
                                 changes={'TB_OFFLINE': '0', 'NODE_HOSTNAME': 'test-node',
                                          'NODE_AUTHKEY': 'must-not-be-used', 'TEST_STATE': status,
                                          'TEST_CALLS': str(calls)})
                if status == 'Stopped':
                    self.assertEqual(calls.read_text(), 'resumed existing preferences')
                else:
                    self.assertFalse(calls.exists())
                self.assertEqual(state.read_text(), 'old identity')

    def exit_runtime(self, backend='Running', systemd=True):
        state = self.prefix / 'var/lib/tailscale/tailscaled.state'
        if backend != 'NeedsLogin':
            state.parent.mkdir(parents=True)
            state.write_text('preserved identity')
        if systemd:
            (self.prefix / 'run/systemd/system').mkdir(parents=True)
        self.stub('id', 'print("0")')
        self.stub('systemctl', 'pass')
        self.stub('sysctl', '''
p=Path(os.environ['TEST_KERNEL']); values=json.loads(p.read_text()) if p.exists() else {}
if sys.argv[1]=='-n': print(values.get(sys.argv[2],0))
elif sys.argv[1]=='-w':
    key,value=sys.argv[2].split('=')
    if os.environ.get('TEST_SYSCTL_FAIL')==key: raise SystemExit(1)
    values[key]=int(value); p.write_text(json.dumps(values))
else: raise SystemExit('unexpected sysctl command')
''')
        self.stub('tailscale', '''
if sys.argv[1]=='version': print('1.104.5')
elif sys.argv[1]=='status': print(json.dumps({'BackendState':os.environ['TEST_STATE']}))
elif sys.argv[1:]==['debug','prefs']:
    if os.environ.get('TEST_PREFS_FAIL'): raise SystemExit(1)
    print(json.dumps({'ControlURL':os.environ.get('TEST_CONTROL_URL','https://control.example.test/')}))
else:
    if sys.argv[1]=='set':
        assert sys.argv[2:] in (['--advertise-exit-node'], ['--advertise-exit-node=true'], ['--advertise-exit-node=false'])
        if sys.argv[2]!='--advertise-exit-node=false':
            assert json.loads(Path(os.environ['TEST_KERNEL']).read_text())=={'net.ipv4.ip_forward':1,'net.ipv6.conf.all.forwarding':1}
        if os.environ.get('TEST_EXIT_SET_FAIL'): raise SystemExit(1)
    with open(os.environ['TEST_CALLS'],'a') as f: f.write(json.dumps(sys.argv[1:])+'\\n')
''')
        self.stub('iptables', 'raise SystemExit("installer must not rewrite firewall rules")')
        return {'TB_OFFLINE':'0', 'ADVERTISE_EXIT_NODE':'true', 'TEST_STATE':backend,
                'TEST_KERNEL':str(self.base/'kernel.json'), 'TEST_CALLS':str(self.base/'calls'),
                'NODE_AUTHKEY':'first-key' if backend=='NeedsLogin' else 'must-not-be-used'}

    def test_exit_enables_forwarding_before_advertising_and_keeps_identity(self):
        changes = self.exit_runtime()
        self.run_install(role='node', changes=changes)
        config = self.prefix / 'etc/sysctl.d/99-tailbridge-exit-node.conf'
        self.assertEqual(config.read_text(), 'net.ipv4.ip_forward=1\nnet.ipv6.conf.all.forwarding=1\n')
        self.assertEqual(config.stat().st_mode & 0o777, 0o644)
        self.assertEqual(json.loads((self.base/'kernel.json').read_text()),
                         {'net.ipv4.ip_forward':1,'net.ipv6.conf.all.forwarding':1})
        self.assertEqual(json.loads((self.base/'calls').read_text()), ['set','--advertise-exit-node=true'])
        self.assertEqual((self.prefix/'var/lib/tailscale/tailscaled.state').read_text(), 'preserved identity')
        self.run_install(role='node', changes=changes)
        self.assertEqual(config.read_text().count('net.ipv4.ip_forward'), 1)

    def test_existing_node_rejects_wrong_or_unknown_control_before_tailnet_changes(self):
        changes = self.exit_runtime()
        for backend in ('Running', 'Stopped'):
            for prefs in ({'TEST_CONTROL_URL': 'https://other.example.test'},
                          {'TEST_CONTROL_URL': ''}, {'TEST_PREFS_FAIL': '1'}):
                with self.subTest(backend=backend, prefs=prefs):
                    result = self.run_install('--force', role='node', expected=2,
                                              changes={**changes, 'TEST_STATE': backend, **prefs})
                    self.assertFalse((self.base / 'calls').exists())
                    self.assertIn('state preserved', result.stderr)
                    self.assertEqual((self.prefix / 'var/lib/tailscale/tailscaled.state').read_text(),
                                     'preserved identity')

    def test_stopped_node_with_custom_state_path_preserves_preferences(self):
        changes = self.exit_runtime(backend='Stopped')
        (self.prefix / 'var/lib/tailscale/tailscaled.state').unlink()
        self.run_install(role='node', expected=2,
                         changes={**changes, 'TEST_CONTROL_URL': 'https://other.example.test'})
        self.assertFalse((self.base / 'calls').exists())
        self.run_install(role='node', changes=changes)
        calls = [json.loads(line) for line in (self.base / 'calls').read_text().splitlines()]
        self.assertEqual(calls, [['up'], ['set', '--advertise-exit-node=true']])

    def test_control_rejects_directory_before_publishing_any_file(self):
        self.config('derp.yaml').mkdir(parents=True)
        self.config().write_bytes(b'original configuration')
        self.run_install('--force', expected=1)
        self.assertEqual(self.config().read_bytes(), b'original configuration')
        self.assertEqual(list(self.config('derp.yaml').iterdir()), [])
        self.assertFalse(self.config('policy.hujson').exists())

    def test_exit_first_registration_precedes_advertisement(self):
        changes = self.exit_runtime(backend='NeedsLogin')
        self.run_install(role='node', changes=changes)
        calls = [json.loads(line) for line in (self.base/'calls').read_text().splitlines()]
        self.assertEqual([call[0] for call in calls], ['up','set'])
        self.assertTrue(any(arg.startswith('--auth-key=file:') for arg in calls[0]))

    def test_exit_unset_or_empty_preserves_existing_configuration(self):
        changes = self.exit_runtime()
        changes.pop('ADVERTISE_EXIT_NODE')
        self.env.pop('ADVERTISE_EXIT_NODE')
        config = self.prefix/'etc/sysctl.d/99-tailbridge-exit-node.conf'
        config.parent.mkdir(parents=True)
        config.write_text('existing sysctl configuration\n')
        for value in (None, ''):
            with self.subTest(value=value):
                environment = changes if value is None else {**changes, 'ADVERTISE_EXIT_NODE':value}
                self.run_install(role='node', changes=environment)
                self.assertEqual(config.read_text(), 'existing sysctl configuration\n')
                self.assertFalse((self.base/'kernel.json').exists())
                self.assertFalse((self.base/'calls').exists())

    def test_exit_false_withdraws_exit_and_preserves_forwarding_and_identity(self):
        changes = self.exit_runtime()
        self.run_install(role='node', changes=changes)
        config = self.prefix/'etc/sysctl.d/99-tailbridge-exit-node.conf'
        before = config.read_bytes(), (self.base/'kernel.json').read_bytes()
        (self.base/'calls').unlink()
        for _ in range(2):
            self.run_install(role='node', changes={**changes, 'ADVERTISE_EXIT_NODE':'false'})
        self.assertTrue((self.base/'calls').exists(), 'false must explicitly withdraw exit advertisement')
        calls = [json.loads(line) for line in (self.base/'calls').read_text().splitlines()]
        self.assertEqual(calls, [['set','--advertise-exit-node=false']] * 2)
        self.assertEqual(before, (config.read_bytes(), (self.base/'kernel.json').read_bytes()))
        self.assertEqual((self.prefix/'var/lib/tailscale/tailscaled.state').read_text(), 'preserved identity')

    def test_exit_false_does_not_enable_forwarding(self):
        changes = self.exit_runtime()
        self.run_install(role='node', changes={**changes, 'ADVERTISE_EXIT_NODE':'false'})
        self.assertTrue((self.base/'calls').exists(), 'false must explicitly withdraw exit advertisement')
        self.assertEqual(json.loads((self.base/'calls').read_text()), ['set','--advertise-exit-node=false'])
        self.assertFalse((self.prefix/'etc/sysctl.d/99-tailbridge-exit-node.conf').exists())
        self.assertFalse((self.base/'kernel.json').exists())

    def test_exit_false_failure_is_reported(self):
        changes = self.exit_runtime()
        self.run_install(role='node', changes={**changes, 'ADVERTISE_EXIT_NODE':'false',
                                              'TEST_EXIT_SET_FAIL':'1'}, expected=1)
        self.assertEqual((self.prefix/'var/lib/tailscale/tailscaled.state').read_text(), 'preserved identity')

    def test_exit_dry_run_and_invalid_inputs_have_no_side_effects(self):
        result = self.run_install('--dry-run', role='node', changes={'ADVERTISE_EXIT_NODE':'true'})
        self.assertIn('forwarding', result.stderr)
        self.assertIn('advertise', result.stderr)
        self.assertFalse(self.prefix.exists())
        result = self.run_install('--dry-run', role='node', changes={'ADVERTISE_EXIT_NODE':'false'})
        self.assertIn('Withdraw exit advertisement', result.stderr)
        self.run_install(role='node', changes={'ADVERTISE_EXIT_NODE':'yes'}, expected=1)
        self.run_install(role='control', changes={'ADVERTISE_EXIT_NODE':'true'}, expected=1)
        self.assertFalse(self.prefix.exists())

    def test_exit_conflicting_file_requires_force_and_rejects_nonfiles(self):
        changes = self.exit_runtime()
        config = self.prefix/'etc/sysctl.d/99-tailbridge-exit-node.conf'
        config.parent.mkdir(parents=True)
        config.write_text('net.ipv4.ip_forward=0\n')
        self.run_install(role='node', changes=changes, expected=1)
        self.assertEqual(config.read_text(), 'net.ipv4.ip_forward=0\n')
        self.assertFalse((self.base/'kernel.json').exists())
        self.assertFalse((self.base/'calls').exists())
        self.run_install('--force', role='node', changes=changes)
        config.unlink()
        other=self.base/'other'; other.write_text('do not modify')
        config.symlink_to(other)
        self.run_install('--force', role='node', changes=changes, expected=1)
        self.assertEqual(other.read_text(), 'do not modify')
        config.unlink()
        config.mkdir()
        calls = (self.base/'calls').read_bytes()
        kernel = (self.base/'kernel.json').read_bytes()
        self.run_install('--force', role='node', changes=changes, expected=1)
        self.assertEqual(list(config.iterdir()), [])
        self.assertEqual((self.base/'calls').read_bytes(), calls)
        self.assertEqual((self.base/'kernel.json').read_bytes(), kernel)

    def test_exit_forwarding_failure_does_not_advertise(self):
        changes = self.exit_runtime()
        self.run_install(role='node', changes={**changes,'TEST_SYSCTL_FAIL':'net.ipv6.conf.all.forwarding'}, expected=1)
        self.assertFalse((self.base/'calls').exists())

    def test_exit_without_systemd_prepares_forwarding_and_defers_advertisement(self):
        changes = self.exit_runtime(backend='NeedsLogin', systemd=False)
        self.run_install(role='node', changes=changes)
        self.assertTrue((self.prefix/'etc/sysctl.d/99-tailbridge-exit-node.conf').exists())
        self.assertTrue((self.base/'kernel.json').exists())
        self.assertFalse((self.base/'calls').exists())

    def test_exit_false_without_systemd_defers_withdrawal(self):
        changes = self.exit_runtime(backend='NeedsLogin', systemd=False)
        result = self.run_install(role='node', changes={**changes, 'ADVERTISE_EXIT_NODE':'false'})
        self.assertIn('tailscale set --advertise-exit-node=false', result.stderr)
        self.assertFalse((self.prefix/'etc/sysctl.d/99-tailbridge-exit-node.conf').exists())
        self.assertFalse((self.base/'calls').exists())

    def control_runtime(self, multiline=True):
        self.stub('id', 'print("0")')
        output = 'headscale version v0.29.8\ncommit: abc\nbuild time: today\nbuild info: release' if multiline else 'headscale version v0.29.8'
        self.stub('headscale', f'print({output!r}) if sys.argv[1] == "version" else None')
        self.stub('curl', '''
import shutil
args=sys.argv[1:]; url=args[-1]
if '/files/' not in url: raise SystemExit(22)
shutil.copyfile(Path(os.environ['TB_TEMPLATE_DIR']) / url.rsplit('/',1)[1], args[args.index('--output')+1])
''')
        self.stub('runuser', 'os.execvp(sys.argv[4], sys.argv[4:])')
        self.stub('python3', 'pass')
        self.stub('install', '''
import subprocess
args = sys.argv[1:]
with open(os.environ['TEST_INSTALL_CALLS'], 'a') as f: f.write(json.dumps(args)+'\\n')
clean=[]
while args:
    arg=args.pop(0)
    if arg in ('-o','-g'): args.pop(0)
    else:
        if arg.startswith(('/var/lib/headscale','/run/headscale')): arg=os.environ['TB_PREFIX']+arg
        clean.append(arg)
raise SystemExit(subprocess.call(['/usr/bin/install', *clean]))
''')
        return {'TB_OFFLINE': '0', 'TLS_HOSTNAME': 'control.example.test',
                'ACME_EMAIL': 'ops@example.test', 'TLS_CERT_PATH': '',
                'TLS_KEY_PATH': '', 'TEST_INSTALL_CALLS': str(self.base / 'install-calls')}

    def test_installed_headscale_multiline_version_is_accepted(self):
        self.run_install(changes=self.control_runtime())
        self.assertTrue(self.config().is_file())

    def test_failed_control_validation_restores_all_files_and_permissions(self):
        changes = self.control_runtime()
        originals = {'config.yaml': (b'original configuration', 0o600),
                     'derp.yaml': (b'original regions', 0o640),
                     'policy.hujson': (b'original grants', 0o644)}
        self.config().parent.mkdir(parents=True)
        for name, (content, mode) in originals.items():
            self.config(name).write_bytes(content)
            self.config(name).chmod(mode)
        (self.prefix / 'run/systemd/system').mkdir(parents=True)
        self.stub('systemctl', 'Path(os.environ["TEST_STARTED"]).touch()')
        self.stub('headscale', '''
if sys.argv[1] == 'version': print('headscale version v0.29.8')
elif sys.argv[1] == os.environ['TEST_FAIL_CHECK']: raise SystemExit(1)
''')
        for check in ('configtest', 'policy'):
            with self.subTest(check=check):
                self.run_install('--force', expected=1, changes={**changes, 'TEST_FAIL_CHECK': check,
                                 'TEST_STARTED': str(self.base / 'started')})
                for name, (content, mode) in originals.items():
                    self.assertEqual(self.config(name).read_bytes(), content)
                    self.assertEqual(self.config(name).stat().st_mode & 0o777, mode)
                self.assertFalse((self.base / 'started').exists())

    def test_failed_first_control_validation_removes_new_files(self):
        changes = self.control_runtime()
        self.stub('headscale', '''
if sys.argv[1] == 'version': print('headscale version v0.29.8')
elif sys.argv[1] == 'configtest': raise SystemExit(1)
''')
        self.run_install(expected=1, changes=changes)
        for name in ('config.yaml', 'derp.yaml', 'policy.hujson'):
            self.assertFalse(self.config(name).exists())

    def test_partial_control_write_failure_removes_new_files(self):
        self.stub('mv', '''
import subprocess
if Path(sys.argv[-1]).name == 'policy.hujson': raise SystemExit(1)
raise SystemExit(subprocess.call(['/bin/mv', *sys.argv[1:]]))
''')
        self.run_install(expected=1)
        self.assertEqual(list(self.config().parent.iterdir()), [])

    def test_initial_policy_validation_does_not_require_running_headscale(self):
        changes = self.control_runtime()
        self.stub('headscale', '''
if sys.argv[1] == 'version': print('headscale version v0.29.8')
elif sys.argv[1:3] == ['policy', 'check']:
    if '--bypass-grpc-and-access-database-directly' not in sys.argv:
        raise SystemExit('Headscale is not running; gRPC socket is unavailable')
    if '--force' not in sys.argv:
        raise SystemExit('Offline validation would prompt for confirmation')
''')
        self.run_install(changes=changes)

    def test_policy_validation_does_not_bypass_existing_server_endpoint(self):
        path = self.prefix / 'run/headscale/headscale.sock'
        path.parent.mkdir(parents=True)
        path.touch()
        changes = self.control_runtime()
        self.stub('headscale', '''
if sys.argv[1] == 'version': print('headscale version v0.29.8')
elif sys.argv[1:3] == ['policy', 'check'] and '--bypass-grpc-and-access-database-directly' in sys.argv:
    raise SystemExit('Do not bypass a running server to access its database')
''')
        self.run_install(changes=changes)

    def test_control_prepares_parent_state_directory_for_service_user(self):
        self.run_install(changes=self.control_runtime(multiline=False))
        calls = [json.loads(line) for line in (self.base / 'install-calls').read_text().splitlines()]
        owned = [arg for call in calls if '-o' in call and 'headscale' in call for arg in call]
        self.assertIn(str(self.prefix / 'var/lib/headscale'), owned)

    def test_existing_control_identity_can_be_read_by_service_without_replacement(self):
        changes = self.control_runtime(multiline=False)
        identity = self.prefix / 'var/lib/headscale/noise_private.key'
        identity.parent.mkdir(parents=True)
        identity.write_bytes(b'preserved noise identity')
        identity.chmod(0o600)
        ownership = self.base / 'ownership'
        self.stub('chown', 'Path(os.environ["TEST_OWNERSHIP"]).write_text(json.dumps(sys.argv[1:]))')
        self.run_install(changes={**changes, 'TEST_OWNERSHIP': str(ownership)})
        self.assertTrue(ownership.exists(), 'existing identity must be accessible to the service account')
        self.assertIn(str(identity), json.loads(ownership.read_text()))
        self.assertEqual(identity.read_bytes(), b'preserved noise identity')
        self.assertEqual(identity.stat().st_mode & 0o777, 0o600)

    def test_derper_uses_official_go_download_metadata(self):
        changes = self.derp_runtime()
        binary = self.prefix / 'usr/local/bin/derper'
        old_program = '#!/usr/bin/env bash\necho 0.0.0\n'
        binary.write_text(old_program)
        previous = binary.open('rb')
        self.addCleanup(previous.close)
        self.stub('id', 'print("0")')
        self.stub('go', 'print("go version go0.0.0 linux/arm64")')
        self.stub('curl', '''
import hashlib, shutil
args=sys.argv[1:]; out=Path(args[args.index('--output')+1]); url=args[-1]
if '/files/' in url: shutil.copyfile(Path(os.environ['TB_TEMPLATE_DIR']) / url.rsplit('/',1)[1], out)
elif url == 'https://go.dev/dl/?mode=json&include=all':
    out.write_text(json.dumps([{'version':'go1.27.4','files':[
        {'filename':'go1.27.4.linux-amd64.tar.gz','sha256':'a'*64},
        {'filename':'go1.27.4.linux-arm64.tar.gz','sha256':hashlib.sha256(b'archive').hexdigest()}]}]))
elif url == 'https://go.dev/dl/go1.27.4.linux-arm64.tar.gz': out.write_bytes(b'archive')
else: raise SystemExit(22)
''')
        self.stub('sha256sum', '''
import hashlib
digest, path = Path(sys.argv[2]).read_text().strip().split('  ',1)
raise SystemExit(0 if hashlib.sha256(Path(path).read_bytes()).hexdigest()==digest else 1)
''')
        self.stub('tar', '''
target=Path(sys.argv[sys.argv.index('-C')+1])/'go/bin/go'
target.parent.mkdir(parents=True)
code='import os,sys,json\\nfrom pathlib import Path\\nif sys.argv[1]=="version": print("go version go1.27.4 linux/arm64")\\nelse:\\n Path(os.environ["TEST_GO_ENV"]).write_text(json.dumps({k:os.environ.get(k) for k in ("http_proxy","https_proxy","HTTP_PROXY","HTTPS_PROXY")}))\\n p=Path(os.environ["GOBIN"]); p.mkdir(); (p/"derper").write_text("built derper")\\n'
target.write_text('#!'+sys.executable+'\\n'+code); target.chmod(0o755)
''')
        go_env = self.base / 'go-env'
        self.run_install(role='derp', changes={**changes, 'PROXY': 'http://127.0.0.1:7890',
                                             'TEST_GO_ENV': str(go_env)})
        self.assertEqual((self.prefix / 'usr/local/bin/derper').read_text(), 'built derper')
        self.assertEqual(set(json.loads(go_env.read_text()).values()), {'http://127.0.0.1:7890'})
        self.assertEqual(previous.read(), old_program.encode(), 'running binary must be replaced atomically')


if __name__ == '__main__':
    unittest.main()
