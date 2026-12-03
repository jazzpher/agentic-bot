"""Regression tests for config env parsing, prompt/memory caching, thread safety, scheduler atomicity,
Windows process-tree kill, and backup zip-slip hardening."""
import datetime as dt
import importlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from agent_loop import Workspace
from agenticbot import agent as agent_core, backup, config as gconfig, sandbox
from agenticbot.approvals import SandboxPolicy
from agenticbot.memory import MemoryStore
from agenticbot.scheduler import Scheduler
from agenticbot.tools import ToolContext, ToolRegistry, ToolSpec, default_registry
from test_agenticbot_agent import scripted, text_events, tool_call_events


class ConfigEnvTests(unittest.TestCase):
    def test_tests_read_only_accepts_1_and_on(self):
        try:
            for val, expected in (('1', True), ('on', True), ('true', True), ('0', False), ('off', False), ('', False)):
                with mock.patch.dict(os.environ, {'AGENTIC_TESTS_READ_ONLY': val}, clear=False):
                    importlib.reload(gconfig)
                    self.assertIs(gconfig.TESTS_READ_ONLY, expected, f'val={val!r}')
        finally:
            importlib.reload(gconfig)

    def test_agentic_searxng_url_is_honored(self):
        try:
            env = {'AGENTIC_SEARXNG_URL': 'https://searx.example', 'SEARXNG_URL': ''}
            with mock.patch.dict(os.environ, env, clear=False):
                importlib.reload(gconfig)
                self.assertEqual(gconfig.SEARXNG_URL, 'https://searx.example')
            env2 = {'AGENTIC_SEARXNG_URL': '', 'SEARXNG_URL': 'https://legacy-searx.example'}
            with mock.patch.dict(os.environ, env2, clear=False):
                importlib.reload(gconfig)
                self.assertEqual(gconfig.SEARXNG_URL, 'https://legacy-searx.example')
        finally:
            importlib.reload(gconfig)


class MemoryAndPromptStabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = 1_700_000_000.0
        self.store = MemoryStore(Path(self.tmp.name) / 'mem.sqlite3', clock=lambda: self.now)
        self.addCleanup(self.store.close)
        self.ws = Workspace(Path(self.tmp.name) / 'ws')
        self.reg = default_registry(plugins_too=False)
        self.cfg = ('key', 'https://api.example.test/v1/chat/completions', 'model-x')

    def test_relevant_batches_uses_and_honors_injected_clock_and_record_use(self):
        m1 = self.store.save('alice', 'Prefers replies in Taglish', pinned=True)
        m2 = self.store.save('alice', 'Main repo uses Flask and SQLite')
        self.now += 50.0
        rows = self.store.relevant('alice', 'Flask', record_use=False)
        self.assertEqual(len(rows), 2)
        self.assertEqual(self.store.get('alice', m1['id'])['uses'], 0)
        self.assertIsNone(self.store.get('alice', m1['id'])['last_used'])

        rows = self.store.relevant('alice', 'Flask', record_use=True)
        self.assertEqual(len(rows), 2)
        for mid in (m1['id'], m2['id']):
            got = self.store.get('alice', mid)
            self.assertEqual(got['uses'], 1)
            self.assertEqual(got['last_used'], self.now)

    def test_multistep_turn_freezes_date_and_increments_memory_uses_once(self):
        m = self.store.save('alice', 'Prefers replies in Taglish', pinned=True)
        ctx = ToolContext(workspace=self.ws, session_id='alice', policy=SandboxPolicy(mode='workspace-write'),
                          extras={'memory': self.store, 'owner': 'alice'})
        times = iter([
            dt.datetime(2026, 12, 3, 9, 30),
            dt.datetime(2026, 12, 3, 9, 31),
            dt.datetime(2026, 12, 3, 9, 32),
            dt.datetime(2026, 12, 3, 9, 33),
        ])

        class FakeDateTime(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return next(times, dt.datetime(2026, 12, 3, 9, 35))

        fn = scripted([
            tool_call_events('write_file', {'path': 'a.txt', 'content': '1'}, call_id='c1'),
            tool_call_events('read_file', {'path': 'a.txt'}, call_id='c2'),
            text_events('Done.'),
        ])
        events = []
        with mock.patch.object(agent_core.datetime, 'datetime', FakeDateTime):
            res = agent_core.run_turn([{'role': 'user', 'content': 'write and read'}],
                                      self.reg, ctx, self.cfg, events.append, stream_fn=fn)
        self.assertEqual(res.status, 'completed')
        self.assertEqual(len(fn.calls), 3)
        # System prompt Date stays identical across all 3 steps despite clock advancing.
        sys_prompts = [c['messages'][0]['content'] for c in fn.calls]
        self.assertEqual(sys_prompts[0], sys_prompts[1])
        self.assertEqual(sys_prompts[1], sys_prompts[2])
        self.assertIn('2026-12-03 09:30', sys_prompts[0])
        # Memory uses incremented exactly once for the whole turn (not context_info + 3 steps = 4).
        self.assertEqual(self.store.get('alice', m['id'])['uses'], 1)

    def test_memory_mutation_mid_turn_refreshes_prompt_cache(self):
        ctx = ToolContext(workspace=self.ws, session_id='alice', policy=SandboxPolicy(mode='workspace-write'),
                          extras={'memory': self.store, 'owner': 'alice'})
        fn = scripted([
            tool_call_events('save_memory', {'text': 'User favorite color is cobalt blue'}, call_id='c1'),
            text_events('Noted!'),
        ])
        res = agent_core.run_turn([{'role': 'user', 'content': 'remember my favorite color is cobalt blue'}],
                                  self.reg, ctx, self.cfg, lambda e: None, stream_fn=fn)
        self.assertEqual(res.status, 'completed')
        self.assertNotIn('cobalt blue', fn.calls[0]['messages'][0]['content'])
        self.assertIn('cobalt blue', fn.calls[1]['messages'][0]['content'])


class ThreadSafetyAndSchedulerTests(unittest.TestCase):
    def test_tool_registry_concurrent_mutation_and_iteration(self):
        reg = ToolRegistry()
        for i in range(10):
            reg.register(ToolSpec(f'base_{i}', 'base', {'type': 'object', 'properties': {}}, lambda ctx: 'ok'))
        errors = []
        stop = threading.Event()

        def mutator():
            try:
                for i in range(100):
                    name = f'mcp__srv__t{i % 20}'
                    reg.unregister(name)
                    reg.register(ToolSpec(name, 'mcp', {'type': 'object', 'properties': {}}, lambda ctx: 'ok'))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                stop.set()

        def reader():
            try:
                while not stop.is_set():
                    list(reg.specs())
                    reg.describe()
                    reg.names()
                    reg.subset(['base_0', 'mcp__srv__t0'])
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=mutator)] + [threading.Thread(target=reader) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(errors, [])

    def test_scheduler_trigger_async_is_atomic_and_releases_on_error(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        started = threading.Event()
        release = threading.Event()
        runs = []

        def slow_runner(job):
            runs.append(job['id'])
            started.set()
            release.wait(5)
            raise RuntimeError('boom')

        sched = Scheduler(Path(tmp.name) / 's.sqlite3', runner=slow_runner, tick=60)
        self.addCleanup(sched.close)
        job = sched.add('alice', 'every 2 hours', 'check status', 'Check')

        barrier = threading.Barrier(6)
        results = []
        lock = threading.Lock()

        def fire():
            barrier.wait()
            ok = sched.trigger_async(job)
            with lock:
                results.append(ok)

        threads = [threading.Thread(target=fire) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        self.assertTrue(started.wait(5))
        self.assertEqual(results.count(True), 1, f'expected exactly 1 winner, got {results}')
        release.set()
        # Wait briefly for worker thread to clean up self.running after error.
        deadline = time.monotonic() + 5
        while job['id'] in sched.running and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertNotIn(job['id'], sched.running)
        self.assertEqual(len(runs), 1)
        after = sched.get('alice', job['id'])
        self.assertEqual(after['last_status'], 'error')


class BackupAndSandboxHardeningTests(unittest.TestCase):
    def test_backup_rejects_backslash_and_drive_traversal(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for bad_name in (r'a\..\escape.txt', 'C:escape.txt', r'C:\Windows\evil.txt'):
            zpath = Path(tmp.name) / 'evil.zip'
            with zipfile.ZipFile(zpath, 'w') as zf:
                zf.writestr(backup.MANIFEST, json.dumps({'format': 1, 'files': 1, 'databases': []}))
                zf.writestr(bad_name, 'bad')
            with self.assertRaises(backup.BackupError, msg=bad_name):
                backup.restore_backup(zpath, Path(tmp.name) / 'target')

    @unittest.skipUnless(os.name == 'nt', 'Windows process-tree kill test')
    def test_windows_subprocess_kill_terminates_child_process_tree(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        pid_file = Path(tmp.name) / 'child.pid'
        script_file = Path(tmp.name) / 'child.py'
        script_file.write_text(
            'import os, pathlib, time\n'
            f'pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n'
            'time.sleep(30)\n',
            encoding='utf-8',
        )
        cmd = f'{sys.executable} child.py'
        stop = threading.Event()

        def trigger_stop():
            deadline = time.monotonic() + 5
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            stop.set()

        t = threading.Thread(target=trigger_stop, daemon=True)
        t.start()
        res = sandbox.SubprocessBackend().run(cmd, tmp.name, timeout=15, network=False, stop=stop)
        t.join(timeout=5)
        self.assertTrue(res.stopped, f'expected stopped=True, got {res!r}')
        self.assertTrue(pid_file.exists(), 'child process should have started before stop')
        child_pid = int(pid_file.read_text().strip())
        # Verify the grandchild Python process is actually dead (not orphaned by cmd.exe kill).
        # Never use os.kill(pid, 0) on Windows (0 is CTRL_C_EVENT there); query kernel32 directly.
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        time.sleep(0.2)
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, child_pid)
        alive = False
        if handle:
            try:
                code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    alive = (code.value == STILL_ACTIVE)
            finally:
                kernel32.CloseHandle(handle)
        self.assertFalse(alive, f'child process {child_pid} was orphaned after Stop')


if __name__ == '__main__':
    unittest.main()
