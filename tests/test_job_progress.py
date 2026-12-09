import contextlib
import io
import unittest
from skillweaver.util.job_progress import JobProgress, latest_progress


class JobProgressTests(unittest.TestCase):
    def test_parallel_out_of_order_completion_counts_finished_units(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            p = JobProgress(3, '轮')
            p.begin('iter_0'); p.begin('iter_1')
            p.finish('iter_1'); p.finish('iter_1')
        state = latest_progress(out.getvalue().splitlines())
        self.assertEqual(state, {'total': 3, 'completed': 1, 'percent': 33.3,
                                'unit': '轮', 'active': ['iter_0']})

    def test_bad_or_partial_lines_do_not_hide_last_valid_progress(self):
        lines = ['SW_PROGRESS {"total":20,"completed":4,"unit":"题","active":["t5"]}',
                 'Step 2', 'SW_PROGRESS {"total":20,"completed":21}',
                 'SW_PROGRESS {', 'SW_PROGRESS null']
        self.assertEqual(latest_progress(lines)['completed'], 4)
        self.assertIsNone(latest_progress(['normal log']))

    def test_completion_and_empty_workload(self):
        for total in (0, 1):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                p = JobProgress(total, '题')
                if total:
                    p.begin('t1'); p.finish('t1')
            s = latest_progress(out.getvalue().splitlines())
            self.assertEqual(s['percent'], 100 if total else 0)
            self.assertEqual(s['active'], [])
