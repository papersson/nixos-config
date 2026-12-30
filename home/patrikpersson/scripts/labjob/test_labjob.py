import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import labjob as lab
import worker
from labjob import choose


class Routing(unittest.TestCase):
    def setUp(self):
        self.stats = {h: dict(cpu_wait_pct=0, memory_wait_pct=0, free_gib=24,
                              disk_gib=50, ac=True) for h in ('z840', 't14')}
        self.busy = dict(z840=4, t14=0)

    def test_prefer_the_spare_worker_for_portable_work_only(self):
        idle = dict(z840=0, t14=0)
        self.assertEqual(choose(self.stats, idle, False), 't14')
        self.assertEqual(choose(self.stats, idle, True), 'z840')
        self.assertEqual(choose(self.stats, dict(z840=0, t14=1), False), 'z840')

    def test_unavailable_laptop_falls_back_or_waits(self):
        for constraint in [None, dict(ac=False), dict(free_gib=7), dict(disk_gib=9),
                           dict(memory_wait_pct=1), dict(cpu_wait_pct=15)]:
            with self.subTest(constraint=constraint):
                laptop = None if constraint is None else {**self.stats['t14'], **constraint}
                stats = dict(self.stats, t14=laptop)
                self.assertEqual(choose(stats, dict(z840=0, t14=0), False), 'z840')
                self.assertIsNone(choose(stats, self.busy, False))

    def test_overflow(self):
        self.assertEqual(choose(self.stats, self.busy, False), 't14')
        self.assertIsNone(choose(self.stats, self.busy, True))
        self.assertIsNone(choose(self.stats, dict(z840=4, t14=1), False))

    def test_pressure(self):
        for key, value in [('cpu_wait_pct', 15), ('memory_wait_pct', 1),
                           ('free_gib', 15), ('disk_gib', 9)]:
            s = dict(self.stats, z840={**self.stats['z840'], key:value})
            self.assertEqual(choose(s, dict(z840=0,t14=0), False), 't14')
            self.assertIsNone(choose(s, dict(z840=0,t14=0), True))

    def test_offline_or_on_battery(self):
        self.stats['t14']['ac'] = False
        self.assertIsNone(choose(self.stats, self.busy, False))
        self.stats['t14'] = None
        self.assertIsNone(choose(self.stats, self.busy, False))

    def test_batch_reserves_one_laptop_slot_and_four_server_slots(self):
        with tempfile.TemporaryDirectory() as d, patch.object(lab, 'JOBS', Path(d)):
            jobs = []
            for i, primary in enumerate([False, True, False, False, False, False]):
                root = Path(d) / f'{i:016x}'
                root.mkdir()
                lab.write(root/'job.json', dict(primary=primary, revision='abc'))
                lab.write(root/'state.json', dict(phase='queued', revision='abc'))
                os.utime(root/'state.json', (i+1, i+1))
                jobs.append(root)
            with patch.object(lab, 'stats', return_value=self.stats), \
                    patch.object(lab, 'start') as start, patch.object(lab, 'send_data') as send:
                lab.tick()
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.args[1]['id'], jobs[0].name)
            self.assertEqual([call.args[0] for call in start.call_args_list], jobs[1:5])
            self.assertEqual(lab.read(jobs[5]/'state.json')['phase'], 'queued')

    def test_disconnect_during_collection_does_not_block_primary(self):
        with tempfile.TemporaryDirectory() as d, patch.object(lab, 'JOBS', Path(d)):
            remote, local = Path(d)/'remote', Path(d)/'local'
            remote.mkdir()
            local.mkdir()
            lab.write(remote/'state.json', dict(phase='running', node='t14'))
            lab.write(local/'state.json', dict(phase='queued'))
            lab.write(local/'job.json', dict(primary=True, revision='abc'))
            with patch.object(lab, 'send_data', return_value=b'{"finished_at":"now","exit_code":0}'), \
                 patch.object(lab.sp, 'run', side_effect=OSError('disconnected')), \
                 patch.object(lab, 'stats', return_value=self.stats), \
                 patch.object(lab, 'start') as start, self.assertLogs(level='WARNING'):
                lab.tick()
                start.assert_called_once_with(local)
            self.assertEqual(lab.read(remote/'state.json')['phase'], 'running')


class WorkerPaths(unittest.TestCase):
    def test_job_local_temporary_files_survive_neither_run_nor_patch(self):
        with tempfile.TemporaryDirectory() as d:
            job = Path(d)
            source = job / 'source'
            source.mkdir()
            subprocess.run(['git', 'init', '-q', str(source)], check=True)
            (source/'input').write_text('portable')
            subprocess.run(['git', 'add', '--', 'input'], cwd=source, check=True)
            tree = subprocess.check_output(['git', 'write-tree'], cwd=source, text=True).strip()
            subprocess.run(['git', 'archive', '-o', str(job/'source.tar'), tree], cwd=source, check=True)
            script = """
import os, pathlib, tempfile
root = pathlib.Path(tempfile.gettempdir())
assert root == pathlib.Path(os.environ['CLAUDE_CODE_TMPDIR'])
assert root == pathlib.Path(os.environ['TMPDIR'])
assert root.parent == pathlib.Path.cwd().parent
assert root.stat().st_mode & 0o077 == 0
(root / 'scratch').write_text('temporary')
print(root)
"""
            lab.write(job/'job.json', dict(revision='fixture', argv=[
                'env', 'TMPDIR=/tank/work/tmp', 'OTHER=x', 'CLAUDE_CODE_TMPDIR=/tank/work/tmp',
                sys.executable, '-IB', '-c', script]))
            self.addCleanup(os.umask, os.umask(0o077))
            with patch.object(worker.socket, 'gethostname', return_value='t14'):
                self.assertEqual(worker.main(job), 0, (job/'output.log').read_text())
            self.assertEqual(lab.read(job/'result.json')['exit_code'], 0,
                             (job/'output.log').read_text())
            root = Path((job/'output.log').read_text().splitlines()[-1])
            self.assertFalse(root.exists())
            self.assertEqual((job/'changes.patch').read_bytes(), b'')

    def test_do_not_rewrite_shell_programs_arguments_or_custom_directories(self):
        for words in [['echo', 'TMPDIR=/tank/work/tmp'],
                      ['env', 'echo', 'TMPDIR=/tank/work/tmp'],
                      ['sh', '-ec', 'export TMPDIR=/tank/work/tmp'],
                      ['env', 'TMPDIR=/tmp/custom', 'test'],
                      ['env', 'OTHER=/tank/work/tmp', 'test']]:
            self.assertEqual(worker.portable_argv(words, '/tmp/job'), words)
