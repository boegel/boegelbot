import contextlib
import importlib.util
import io
import os
import sys
import types
import unittest
from unittest import mock


def _build_easybuild_stubs():
    """Create minimal deterministic EasyBuild stubs without polluting sys.modules globally."""
    class EasyBuildError(Exception):
        pass

    module_names = (
        'easybuild',
        'easybuild.tools',
        'easybuild.tools.build_log',
        'easybuild.tools.config',
        'easybuild.tools.github',
        'easybuild.tools.py2vs3',
        'easybuild.tools.run',
        'easybuild.tools.systemtools',
        'easybuild.base',
        'easybuild.base.generaloption',
        'easybuild.base.rest',
    )
    stubs = {}
    for name in module_names:
        stubs[name] = types.ModuleType(name)

    stubs['easybuild.tools.build_log'].EasyBuildError = EasyBuildError
    stubs['easybuild.tools.build_log'].print_warning = lambda msg: None
    stubs['easybuild.tools.config'].init_build_options = lambda *args, **kwargs: None

    gh_mod = stubs['easybuild.tools.github']
    gh_mod.GITHUB_API_URL = 'https://api.github.com'
    gh_mod.GITHUB_MAX_PER_PAGE = 100
    gh_mod.GITHUB_PR_STATE_OPEN = 'open'
    gh_mod.STATUS_PENDING = 'pending'
    gh_mod.STATUS_SUCCESS = 'success'
    gh_mod.fetch_github_token = lambda *args, **kwargs: None
    gh_mod.post_comment_in_issue = lambda *args, **kwargs: None
    gh_mod.fetch_pr_data = lambda *args, **kwargs: ({}, None)

    stubs['easybuild.tools.py2vs3'].HTTPError = Exception
    stubs['easybuild.tools.run'].run_cmd = lambda *args, **kwargs: ('', 0)
    stubs['easybuild.tools.systemtools'].get_system_info = lambda: {'hostname': 'test-host'}
    stubs['easybuild.base.generaloption'].simple_option = lambda *args, **kwargs: None
    stubs['easybuild.base.rest'].RestClient = object
    return stubs


def _load_isolated_boegelbot():
    """Load boegelbot.py under temporary EasyBuild stubs so sys.modules stays clean."""
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
    boegelbot_path = os.path.join(repo_root, 'boegelbot.py')
    stubs = _build_easybuild_stubs()
    spec = importlib.util.spec_from_file_location('_boegelbot_under_test', boegelbot_path)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, stubs):
        spec.loader.exec_module(module)
    return module


boegelbot = _load_isolated_boegelbot()


PR_TEST_CMD = (
    'EB_PR=%(pr)s EB_ARGS=%(eb_args)s EB_CONTAINER=%(container)s '
    'EB_REPO=%(repository)s /opt/software/slurm/bin/sbatch '
    '--job-name test_PR_%(pr)s --ntasks=%(core_cnt)s '
    '~/boegelbot/eb_from_pr_upload_generoso.sh'
)

ZEN3_PR_TEST_CMD = (
    'EB_PR=%(pr)s EB_ARGS=%(eb_args)s EB_CONTAINER=%(container)s '
    'EB_REPO=%(repository)s EB_BRANCH=%(eb_branch)s '
    '/opt/software/slurm/bin/sbatch --job-name test_PR_%(pr)s '
    '--ntasks=%(core_cnt)s %(slurm_args)s '
    '~/boegelbot/eb_from_pr_upload_jsc-zen3.sh'
)


def _make_notification(pr_id, title='Test PR', thread_id='1001'):
    return {
        'full_repo_name': 'easybuilders/easybuild-easyconfigs',
        'reason': 'mention',
        'subject': {
            'title': title,
            'type': 'PullRequest',
            'url': 'https://api.github.com/repos/easybuilders/easybuild-easyconfigs/pulls/%s' % pr_id,
        },
        'thread_id': thread_id,
        'timestamp': '2026-12-29T12:00:00Z',
        'unread': True,
    }


def _make_pr_data(comments):
    return {'issue_comments': comments}


def _comment(comment_id, body, login='boegel'):
    return {
        'id': comment_id,
        'user': {'login': login},
        'body': body,
    }


class ParsePrTestArgsTest(unittest.TestCase):

    def test_plain_comment_with_apostrophe_allowed(self):
        """Normal prose with apostrophes and no custom args should not raise."""
        self.assertEqual(boegelbot.parse_pr_test_args(" please test @ generoso\nLet's test this!"), {})

    def test_valid_core_cnt_and_custom_args(self):
        overrides = boegelbot.parse_pr_test_args(
            ' please test @ generoso\nCORE_CNT="004"\nEB_ARGS="--robot --skip"\n'
            'EB_BRANCH="5.x"\nSLURM_ARGS="--partition=gpu"'
        )
        self.assertEqual(overrides, {
            'core_cnt': '"004"',
            'eb_args': '"--robot --skip"',
            'eb_branch': '"5.x"',
            'slurm_args': '"--partition=gpu"',
        })

    def test_overlong_digit_core_cnt_does_not_raise_int_limit_error(self):
        """Regression test: >4300-digit CORE_CNT must not trigger Python's int() digit limit."""
        huge_nonzero = '9' * 5000
        overrides = boegelbot.parse_pr_test_args(' please test @ generoso\nCORE_CNT=%s' % huge_nonzero)
        self.assertEqual(overrides['core_cnt'], '"%s"' % huge_nonzero)

        huge_zeros = '0' * 5000
        with self.assertRaises(ValueError) as ctx:
            boegelbot.parse_pr_test_args(' please test @ generoso\nCORE_CNT=%s' % huge_zeros)
        self.assertIn('Invalid CORE_CNT value', str(ctx.exception))
        self.assertIn('... (truncated)', str(ctx.exception))

    def test_invalid_core_cnt_values_rejected(self):
        for bad_val in ('--skip', '0', '-4', '', 'abc', '4.5', '4 '):
            with self.subTest(value=bad_val):
                with self.assertRaises(ValueError) as ctx:
                    boegelbot.parse_pr_test_args(' please test @ generoso\nCORE_CNT="%s"' % bad_val)
                self.assertIn('Invalid CORE_CNT value', str(ctx.exception))

        # A quoted value spanning a newline is also rejected as a ValueError.
        with self.assertRaises(ValueError):
            boegelbot.parse_pr_test_args(' please test @ generoso\nCORE_CNT="4\n"')

    def test_unmatched_quote_with_custom_arg_raises(self):
        with self.assertRaises(ValueError) as ctx:
            boegelbot.parse_pr_test_args(' please test @ generoso\nEB_ARGS="--skip')
        self.assertIn("couldn't parse the custom arguments", str(ctx.exception))

    def test_quoted_key_name_and_surrounding_apostrophes_still_validated(self):
        """Quoted keys and apostrophes on surrounding lines must not bypass CORE_CNT validation."""
        for msg in (
            ' please test @ generoso\n"CORE_CNT"=--skip',
            " please test @ generoso\nLet's try this\nCORE_CNT=\"--skip\"\nIt's important",
        ):
            with self.subTest(msg=msg):
                with self.assertRaises(ValueError) as ctx:
                    boegelbot.parse_pr_test_args(msg)
                self.assertIn("Invalid CORE_CNT value '--skip'", str(ctx.exception))


class ProcessNotificationsTest(unittest.TestCase):

    def setUp(self):
        self.orig_dry_run = boegelbot.DRY_RUN
        boegelbot.DRY_RUN = True

    def tearDown(self):
        boegelbot.DRY_RUN = self.orig_dry_run

    def _run_process(self, notifications, pr_data_map, run_cmd_side_effect=None, pr_test_cmd=PR_TEST_CMD,
                     host='generoso'):
        posted_comments = []

        def fake_fetch_pr_data(pr_id, *args, **kwargs):
            return pr_data_map[str(pr_id)], None

        def fake_comment(github, github_user, repository, pr_data, reply_msg, verbose=False):
            posted_comments.append(reply_msg)

        run_cmd_mock = mock.Mock(side_effect=run_cmd_side_effect)
        if run_cmd_side_effect is None:
            run_cmd_mock.return_value = ('Submitted batch job 12345\n', 0)

        with contextlib.redirect_stdout(io.StringIO()), \
             mock.patch.object(boegelbot, 'fetch_pr_data', side_effect=fake_fetch_pr_data), \
             mock.patch.object(boegelbot, 'get_system_info', return_value={'hostname': host}), \
             mock.patch.object(boegelbot, 'run_cmd', run_cmd_mock), \
             mock.patch.object(boegelbot, 'comment', side_effect=fake_comment), \
             mock.patch.object(boegelbot, 'print_warning'):
            result = boegelbot.process_notifications(
                notifications=notifications,
                github=None,
                github_user='boegelbot',
                github_account='easybuilders',
                repository='easybuild-easyconfigs',
                host=host,
                gpuhost='',
                pr_test_cmd=pr_test_cmd,
                core_cnt='4',
                gpu_job_opt=None,
            )

        return run_cmd_mock, posted_comments, result

    def test_invalid_core_cnt_issue_23_and_dedup_on_next_poll(self):
        """Regression test for #23: CORE_CNT="--skip" replies safely and is skipped on re-poll."""
        notifications = [_make_notification('16913', 'Add HiCBricks to Bioconductor 3.15')]
        initial_comments = [_comment(501, '@boegelbot please test @ generoso\nCORE_CNT="--skip"')]
        pr_data_map = {'16913': _make_pr_data(list(initial_comments))}

        run_cmd_mock, posted, _ = self._run_process(notifications, pr_data_map)

        run_cmd_mock.assert_not_called()
        self.assertEqual(len(posted), 1)
        self.assertIn("Invalid CORE_CNT value '--skip'", posted[0])
        self.assertIn("not executed", posted[0])
        self.assertIn("notification for comment with ID 501 processed", posted[0])

        # Second poll sees the bot's reply and must skip the notification completely.
        pr_data_map['16913'] = _make_pr_data(initial_comments + [_comment(502, posted[0], login='boegelbot')])
        run_cmd_mock2, posted2, _ = self._run_process(notifications, pr_data_map)
        run_cmd_mock2.assert_not_called()
        self.assertEqual(posted2, [])

    def test_plain_english_apostrophe_executes_normally(self):
        """A valid request with an English apostrophe and no custom args must still execute."""
        notifications = [_make_notification('16914')]
        pr_data_map = {
            '16914': _make_pr_data([_comment(503, "@boegelbot please test @ generoso\nLet's test this!")]),
        }

        run_cmd_mock, posted, _ = self._run_process(notifications, pr_data_map)

        run_cmd_mock.assert_called_once()
        self.assertEqual(len(posted), 1)
        self.assertIn('* exit code: 0', posted[0])
        self.assertIn('Test results coming soon (I hope)...', posted[0])

    def test_unmatched_quote_in_custom_arg_rejected_without_crash(self):
        notifications = [_make_notification('16915')]
        pr_data_map = {
            '16915': _make_pr_data([_comment(504, '@boegelbot please test @ generoso\nEB_ARGS="--skip')]),
        }

        run_cmd_mock, posted, _ = self._run_process(notifications, pr_data_map)

        run_cmd_mock.assert_not_called()
        self.assertEqual(len(posted), 1)
        self.assertIn("couldn't parse the custom arguments", posted[0])
        self.assertIn('notification for comment with ID 504 processed', posted[0])

    def test_nonzero_exit_code_preserved_and_reported_without_crash(self):
        """Non-zero exit code from run_cmd(log_ok=False) is preserved and reported cleanly."""
        notifications = [_make_notification('16916')]
        pr_data_map = {
            '16916': _make_pr_data([
                _comment(505, '@boegelbot please test @ jsc-zen3\nSLURM_ARGS="--bogus"'),
            ]),
        }

        run_cmd_mock, posted, _ = self._run_process(
            notifications,
            pr_data_map,
            run_cmd_side_effect=lambda cmd, **kwargs: ('sbatch: error: Invalid option\n', 2),
            pr_test_cmd=ZEN3_PR_TEST_CMD,
            host='jsc-zen3',
        )

        run_cmd_mock.assert_called_once()
        cmd = run_cmd_mock.call_args[0][0]
        kwargs = run_cmd_mock.call_args[1]
        self.assertIn('"--bogus"', cmd)
        self.assertIs(kwargs.get('simple'), False)
        self.assertIs(kwargs.get('log_ok'), False)

        self.assertEqual(len(posted), 1)
        self.assertIn('* exit code: 2', posted[0])
        self.assertIn('sbatch: error: Invalid option', posted[0])
        self.assertNotIn('Test results coming soon (I hope)...', posted[0])
        self.assertIn('notification for comment with ID 505 processed', posted[0])

    def test_easybuild_error_does_not_fabricate_exit_code_and_continues_batch(self):
        """EasyBuildError from run_cmd reports the error without fabricating an exit code."""
        notifications = [
            _make_notification('16917', 'Error PR', thread_id='1001'),
            _make_notification('16918', 'Valid PR', thread_id='1002'),
        ]
        pr_data_map = {
            '16917': _make_pr_data([_comment(506, '@boegelbot please test @ generoso')]),
            '16918': _make_pr_data([_comment(507, '@boegelbot please test @ generoso')]),
        }

        call_count = {'n': 0}

        def run_cmd_effect(cmd, **kwargs):
            call_count['n'] += 1
            if call_count['n'] == 1:
                raise boegelbot.EasyBuildError('sbatch binary missing')
            return ('Submitted batch job 999\n', 0)

        run_cmd_mock, posted, _ = self._run_process(
            notifications,
            pr_data_map,
            run_cmd_side_effect=run_cmd_effect,
        )

        self.assertEqual(run_cmd_mock.call_count, 2)
        self.assertEqual(len(posted), 2)
        self.assertNotIn('* exit code:', posted[0])
        self.assertIn('sbatch binary missing', posted[0])
        self.assertIn('No test results will be reported', posted[0])
        self.assertIn('notification for comment with ID 506 processed', posted[0])
        self.assertIn('Submitted batch job 999', posted[1])
        self.assertIn('Test results coming soon (I hope)...', posted[1])

    def test_overlong_output_truncated_while_preserving_details_marker(self):
        """Long command output is bounded so the <details> dedup marker is never dropped."""
        notifications = [_make_notification('16919')]
        pr_data_map = {
            '16919': _make_pr_data([_comment(508, '@boegelbot please test @ generoso')]),
        }
        huge_output = 'X' * 70000

        _, posted, _ = self._run_process(
            notifications,
            pr_data_map,
            run_cmd_side_effect=lambda cmd, **kwargs: (huge_output, 1),
        )

        self.assertEqual(len(posted), 1)
        self.assertLess(len(posted[0]), 20000)
        self.assertIn('... (truncated)', posted[0])
        self.assertIn('notification for comment with ID 508 processed', posted[0])

    def test_valid_custom_args_and_container_succeed(self):
        """Valid CORE_CNT, EB_ARGS, and container request succeed without clobbering return value."""
        notifications = [_make_notification('16920')]
        pr_data_map = {
            '16920': _make_pr_data([
                _comment(
                    509,
                    '@boegelbot please test @ generoso in container centos7.sif\n'
                    'CORE_CNT="16"\nEB_ARGS="--robot --skip"',
                ),
            ]),
        }

        run_cmd_mock, posted, result = self._run_process(notifications, pr_data_map)

        run_cmd_mock.assert_called_once()
        cmd = run_cmd_mock.call_args[0][0]
        self.assertIn('--ntasks="16"', cmd)
        self.assertIn('EB_ARGS="--robot --skip"', cmd)
        self.assertIn('EB_CONTAINER=docker://ghcr.io/easybuilders/centos7.sif', cmd)
        self.assertEqual(result, [])
        self.assertEqual(len(posted), 1)
        self.assertIn('* exit code: 0', posted[0])
        self.assertIn('Test results coming soon (I hope)...', posted[0])

    def test_faulty_notification_does_not_block_subsequent_notifications(self):
        """A faulty comment in one PR must not prevent processing later notifications."""
        notifications = [
            _make_notification('16913', 'Faulty PR', thread_id='1001'),
            _make_notification('16921', 'Valid PR', thread_id='1002'),
        ]
        pr_data_map = {
            '16913': _make_pr_data([_comment(510, '@boegelbot please test @ generoso\nCORE_CNT="--skip"')]),
            '16921': _make_pr_data([_comment(511, '@boegelbot please test @ generoso')]),
        }

        run_cmd_mock, posted, _ = self._run_process(notifications, pr_data_map)

        run_cmd_mock.assert_called_once()
        self.assertIn('EB_PR=16921', run_cmd_mock.call_args[0][0])
        self.assertEqual(len(posted), 2)
        self.assertIn("Invalid CORE_CNT value '--skip'", posted[0])
        self.assertIn('Test results coming soon (I hope)...', posted[1])

    def test_surrounding_apostrophes_do_not_bypass_invalid_core_cnt(self):
        """Apostrophes on surrounding prose lines must not swallow an invalid CORE_CNT line."""
        notifications = [_make_notification('16922')]
        body = (
            "@boegelbot please test @ generoso\n"
            "Let's try this\n"
            'CORE_CNT="--skip"\n'
            "It's important"
        )
        pr_data_map = {'16922': _make_pr_data([_comment(512, body)])}

        run_cmd_mock, posted, _ = self._run_process(notifications, pr_data_map)

        run_cmd_mock.assert_not_called()
        self.assertEqual(len(posted), 1)
        self.assertIn("Invalid CORE_CNT value '--skip'", posted[0])
        self.assertIn('notification for comment with ID 512 processed', posted[0])

    def test_overlong_unknown_command_reply_stays_within_github_limit(self):
        """Even an overlong unknown command comment stays bounded and keeps the <details> marker."""
        notifications = [_make_notification('16923')]
        huge_body = '@boegelbot @ generoso ' + ('A' * 70000)
        pr_data_map = {'16923': _make_pr_data([_comment(513, huge_body)])}

        run_cmd_mock, posted, _ = self._run_process(notifications, pr_data_map)

        run_cmd_mock.assert_not_called()
        self.assertEqual(len(posted), 1)
        self.assertLess(len(posted[0]), 65536)
        self.assertIn('... (truncated)', posted[0])
        self.assertIn('notification for comment with ID 513 processed', posted[0])


if __name__ == '__main__':
    unittest.main()
