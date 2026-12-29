"""Tests for the Python agent: access rules, setup and KES rotation.

Runs against a throwaway pool directory with a stand-in `cardano-cli` and
`systemctl`, so no node, key or service on this machine is touched.
"""

import contextlib
import http.client
import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from http.server import HTTPServer
from unittest import mock

SERVER = os.path.join(os.path.dirname(__file__), "..", "gero-node-monitor-server.py")
TOKEN = "unit-test-token"
COLD_KEY = "ab" * 32

FAKE_CLI = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
opt = lambda name: args[args.index(name) + 1]
fail = os.environ.get("FAKE_CLI_FAIL", "")
if "tip" in args:
    print(json.dumps({"slot": 1296000}))
elif "key-gen-KES" in args:
    if fail == "keygen": sys.exit("keygen refused")
    open(opt("--signing-key-file"), "w").write("new hot.skey")
    open(opt("--verification-key-file"), "w").write("new hot.vkey")
elif "issue-op-cert" in args:
    if fail == "opcert": sys.exit("counter does not match this cold key")
    cold = json.load(open(opt("--cold-signing-key-file")))["cborHex"]
    counter = opt("--operational-certificate-issue-counter-file")
    old = open(counter).read()
    open(counter, "w").write(old + "+1")
    open(opt("--out-file"), "w").write("new op.cert signed by " + cold)
'''


def load_agent():
    spec = importlib.util.spec_from_file_location("agent", SERVER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class AgentTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.pool = os.path.join(self.root, "cnode", "priv", "pool", "p")
        self.bin = os.path.join(self.root, "bin")
        os.makedirs(self.pool)
        os.makedirs(self.bin)
        self.restarts = os.path.join(self.root, "restarts")
        self.script("cardano-cli", FAKE_CLI)
        self.script("systemctl", f'#!/bin/sh\necho "$@" >> "{self.restarts}"\n')
        self.script("chattr", "#!/bin/sh\nexit 0\n")
        for name in ("hot.skey", "hot.vkey", "op.cert", "cold.counter", "vrf.skey"):
            self.write(name, f"old {name}")
        genesis = os.path.join(self.root, "genesis.json")
        with open(genesis, "w") as f:
            json.dump({"slotsPerKESPeriod": 129600}, f)

        env = mock.patch.dict(os.environ, {
            "HOME": self.root,
            "CNODE_HOME": os.path.join(self.root, "cnode"),
            "PATH": self.bin + os.pathsep + os.environ["PATH"],
        })
        env.start()
        self.addCleanup(env.stop)
        # HTTPServer looks up this machine's name when it binds, which can take seconds.
        fqdn = mock.patch("socket.getfqdn", return_value="localhost")
        fqdn.start()
        self.addCleanup(fqdn.stop)
        self.agent = load_agent()
        self.agent.CFG = {
            "authToken": TOKEN,
            "cardanoCliPath": os.path.join(self.bin, "cardano-cli"),
            "cardanoNodeSocket": os.path.join(self.root, "node.socket"),
            "vrfSkeyPath": os.path.join(self.pool, "vrf.skey"),
            "genesisFile": genesis,
            "poolId": "pool1test",
        }

    def script(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, "w") as f:
            f.write(body)
        os.chmod(path, 0o755)

    def write(self, name, content):
        with open(os.path.join(self.pool, name), "w") as f:
            f.write(content)

    def read(self, name):
        with open(os.path.join(self.pool, name)) as f:
            return f.read()

    def request(self, method, path, token=None, body=None):
        server = HTTPServer(("127.0.0.1", 0), self.agent.Handler)
        thread = threading.Thread(target=server.handle_request)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            conn.request(method, path, json.dumps(body) if body is not None else None, headers)
            res = conn.getresponse()
            return res.status, json.loads(res.read())
        finally:
            thread.join(10)
            server.server_close()

    def assert_pool_unchanged(self):
        for name in ("hot.skey", "hot.vkey", "op.cert", "cold.counter"):
            self.assertEqual(self.read(name), f"old {name}")
        self.assertFalse(os.path.exists(self.restarts), "node was restarted")
        self.assert_no_leftovers()

    def assert_no_leftovers(self):
        known = {"hot.skey", "hot.vkey", "op.cert", "cold.counter", "vrf.skey",
                 "kes.start", "cold.skey", "cold.skey.gpg"}
        self.assertEqual(set(os.listdir(self.pool)) - known, set())


class Rotation(AgentTest):
    def test_rotates_and_restarts(self):
        status, body = self.request("POST", "/kes-rotate", TOKEN, {"coldKeyHex": COLD_KEY})
        self.assertEqual((status, body.get("success")), (200, True), body)
        self.assertEqual(self.read("hot.skey"), "new hot.skey")
        self.assertEqual(self.read("op.cert"), "new op.cert signed by 5820" + COLD_KEY)
        self.assertEqual(self.read("cold.counter"), "old cold.counter+1")
        self.assertEqual(self.read("kes.start"), "10")
        mode = stat.S_IMODE(os.stat(os.path.join(self.pool, "hot.skey")).st_mode)
        self.assertEqual(mode, 0o400)
        self.assertTrue(os.path.exists(self.restarts))
        self.assertFalse(os.path.exists(os.path.join(self.pool, "cold.skey")))
        self.assert_no_leftovers()

    def test_needs_a_configured_token(self):
        self.agent.CFG["authToken"] = ""
        status, _ = self.request("POST", "/kes-rotate", body={"coldKeyHex": COLD_KEY})
        self.assertEqual(status, 403)
        self.assert_pool_unchanged()

    def test_keeps_a_cold_key_already_on_disk(self):
        self.write("cold.skey", "the operator's own key")
        self.request("POST", "/kes-rotate", TOKEN, {"coldKeyHex": COLD_KEY})
        self.assertEqual(self.read("cold.skey"), "the operator's own key")

    def test_failed_steps_leave_the_pool_unchanged(self):
        for step in ("keygen", "opcert"):
            with self.subTest(step), mock.patch.dict(os.environ, {"FAKE_CLI_FAIL": step}):
                _, body = self.request("POST", "/kes-rotate", TOKEN, {"coldKeyHex": COLD_KEY})
                self.assertNotIn("success", body)
                self.assertIn("error", body)
                self.assert_pool_unchanged()

    def test_failed_install_puts_the_old_files_back(self):
        real = os.replace

        def failing(src, dst):
            if os.path.basename(dst) == "op.cert" and not os.path.basename(src).startswith("old-"):
                raise OSError("disk full")
            return real(src, dst)

        with mock.patch.object(self.agent.os, "replace", failing):
            _, body = self.request("POST", "/kes-rotate", TOKEN, {"coldKeyHex": COLD_KEY})
        self.assertIn("error", body)
        self.assert_pool_unchanged()

    def test_rejects_a_malformed_cold_key(self):
        for bad in ("zz" * 32, "ab" * 31, 'ab"; true', ["ab"]):
            with self.subTest(bad):
                _, body = self.request("POST", "/kes-rotate", TOKEN, {"coldKeyHex": bad})
                self.assertIn("error", body)
                self.assert_pool_unchanged()


class Access(AgentTest):
    def test_non_ascii_token_is_a_plain_401(self):
        status, _ = self.request("GET", "/versions", "\xe9")
        self.assertEqual(status, 401)

    def start(self, **config):
        self.agent.CFG.update(config)
        out = io.StringIO()
        with mock.patch.object(self.agent, "HTTPServer") as server, \
                mock.patch.object(self.agent, "start_cloudflare_tunnel", return_value=None), \
                contextlib.redirect_stdout(out):
            try:
                self.agent.main()
            except SystemExit as e:
                return e.code, server.called, out.getvalue()
        return 0, server.called, out.getvalue()

    def test_refuses_to_listen_beyond_this_machine_without_a_token(self):
        for host in ("0.0.0.0", "::", "", "10.0.0.5"):
            with self.subTest(host):
                code, served, out = self.start(host=host, authToken="")
                self.assertEqual((code, served), (1, False))
                self.assertIn("authToken", out)

    def test_listens_when_local_or_when_a_token_is_set(self):
        self.assertEqual(self.start(host="127.0.0.1", authToken="")[:2], (0, True))
        self.assertEqual(self.start(host="0.0.0.0", authToken=TOKEN)[:2], (0, True))


class Setup(AgentTest):
    def configure(self, *flags):
        with mock.patch.object(sys, "argv", ["agent", "--config", *flags]), \
                contextlib.redirect_stdout(io.StringIO()):
            self.agent.create_config()
        with open(self.agent.CONFIG_FILE) as f:
            return json.load(f)

    def test_default_config_is_private_and_local(self):
        config = self.configure()
        self.assertEqual(config["host"], "127.0.0.1")
        self.assertIs(config["tunnel"], False)
        self.assertGreaterEqual(len(config["authToken"]), 32)
        self.assertEqual(stat.S_IMODE(os.stat(self.agent.CONFIG_FILE).st_mode), 0o600)

    def test_tightens_permissions_of_an_existing_config(self):
        os.makedirs(self.agent.CONFIG_DIR)
        with open(self.agent.CONFIG_FILE, "w") as f:
            f.write("{}")
        os.chmod(self.agent.CONFIG_FILE, 0o644)
        self.configure()
        self.assertEqual(stat.S_IMODE(os.stat(self.agent.CONFIG_FILE).st_mode), 0o600)

    def test_tunnel_flag_turns_the_tunnel_on(self):
        self.assertIs(self.configure("--tunnel")["tunnel"], True)


if __name__ == "__main__":
    unittest.main()
