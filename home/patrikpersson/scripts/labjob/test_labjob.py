import unittest
from labjob import choose


class Routing(unittest.TestCase):
    def setUp(self):
        self.stats = {h: dict(cpu_wait_pct=0, memory_wait_pct=0, free_gib=24,
                              disk_gib=50, ac=True) for h in ('z840', 't14')}
        self.busy = dict(z840=4, t14=0)

    def test_primary_when_idle(self):
        self.assertEqual(choose(self.stats, dict(z840=0, t14=0), False), 'z840')

    def test_overflow(self):
        self.assertEqual(choose(self.stats, self.busy, False), 't14')
        self.assertIsNone(choose(self.stats, self.busy, True))
        self.assertIsNone(choose(self.stats, dict(z840=4, t14=1), False))

    def test_pressure(self):
        for key, value in [('cpu_wait_pct', 15), ('memory_wait_pct', 1),
                           ('free_gib', 15), ('disk_gib', 9)]:
            s = dict(self.stats, z840={**self.stats['z840'], key:value})
            self.assertEqual(choose(s, dict(z840=0,t14=0), False), 't14')

    def test_offline_or_on_battery(self):
        self.stats['t14']['ac'] = False
        self.assertIsNone(choose(self.stats, self.busy, False))
        self.stats['t14'] = None
        self.assertIsNone(choose(self.stats, self.busy, False))

    def test_disconnect_during_collection_does_not_block_primary(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        import labjob as lab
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
