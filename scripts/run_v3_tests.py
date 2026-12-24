#!/usr/bin/env python3
"""Run V3 unittest discovery concurrently, with a fresh interpreter per filename."""
import argparse
import compileall
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
import json
import math
import os
from pathlib import Path
import py_compile
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
PATTERN = 'v3_*test.py'
BUDGET_VARIABLE = 'BEYIN_V3_TEST_MAX_ACTIVE'
BOUNDED_ACTIVE = 2
# Tests whose own claim needs at least three concurrent participants (client threads,
# held connections and request handlers). --bounded-internal reports each one as not run;
# the default run keeps them unchanged. Every ID must exist, so a renamed test fails.
BOUNDED_STRESS = {
    'v3_ingest_slow_clients_test.IngestSlowClientTest.test_connection_flood_is_capped_and_authenticated_capture_lands':
        '60 concurrent connections fill the connection cap',
    'v3_ingest_slow_clients_test.IngestSlowClientTest.test_same_address_reconnecting_slow_clients_do_not_block_captures':
        '16 reconnecting attacker threads race six captures',
    'v3_ingest_slow_clients_test.IngestSlowClientTest.test_full_server_closes_oldest_slow_connection_for_a_capture':
        'four slow connections and a capture are active at once',
    'v3_ingest_slow_clients_test.IngestSlowClientTest.test_connection_past_its_headers_is_not_closed_for_a_newcomer':
        'an upload, a slow connection and a newcomer share two slots',
    'v3_ingest_slow_clients_test.IngestSlowClientTest.test_one_remote_address_cannot_take_every_slot':
        '40 connections from one address stack against the address quota',
    'v3_ingest_slow_clients_test.IngestSlowClientTest.test_caps_hold_where_shutdown_does_not_wake_a_reader':
        '60 concurrent connections fill the connection cap',
    'v3_ingest_slow_clients_test.IngestSlowClientTest.test_address_cap_holds_where_shutdown_does_not_wake_a_reader':
        '40 connections from one address stack against the address quota',
    'v3_web_slow_client_test.SlowClientTest.test_request_work_still_runs_one_at_a_time':
        'four concurrent clients prove that request work is serialized',
    'v3_extras_kullanim_paneli_session_sockets_test.SlowClientTest.test_idle_and_half_sent_connections_are_dropped_and_the_owner_still_gets_in':
        'twelve held connections and the owner request are open at once',
    'v3_extras_kullanim_paneli_session_sockets_test.SlowClientTest.test_connections_beyond_the_cap_are_turned_away_at_once':
        'the full 32-connection cap is held open',
}


def bounded_module(filename):
    """Run one module like python -m unittest, reporting registered stress tests as not run."""
    expected = {test_id: reason for test_id, reason in BOUNDED_STRESS.items()
                if test_id.split('.', 1)[0] == Path(filename).stem}

    class BoundedLoader(unittest.TestLoader):
        def discover(self, *args, **kwargs):
            suite = super().discover(*args, **kwargs)
            found = set()

            def mark(tests):
                for test in tests:
                    if isinstance(test, unittest.TestSuite):
                        mark(test)
                    elif test.id() in expected:
                        found.add(test.id())
                        why = 'Çalıştırılmadı (iki işlik sınır): ' + expected[test.id()]
                        skipped = unittest.skip(why)(lambda: None)
                        setattr(test, test._testMethodName, skipped)
            mark(suite)
            missing = sorted(set(expected) - found)
            if missing:
                raise SystemExit('Registered stress tests were not discovered: ' + ', '.join(missing))
            return suite

    if not sys.flags.safe_path:
        sys.path[0] = str(ROOT)
    # Verbose output names every skipped test with its reason in the module log.
    unittest.main(module=None, testLoader=BoundedLoader(),
                  argv=['unittest', 'discover', '-v', '-s', 'tests', '-p', filename])


def profile_module(filename, report):
    durations = []

    class TimedResult(unittest.TextTestResult):
        def startTest(self, test):
            self.started = time.perf_counter()
            super().startTest(test)

        def stopTest(self, test):
            durations.append((time.perf_counter() - self.started, test.id()))
            super().stopTest(test)

    class TimedRunner(unittest.TextTestRunner):
        resultclass = TimedResult

    # Match python -m unittest's import root, discovery and runner defaults.
    if not sys.flags.safe_path:
        sys.path[0] = str(ROOT)
    with Path(report).open('x', encoding='utf-8') as report_file:
        try:
            unittest.main(module=None, testRunner=TimedRunner,
                          argv=['unittest', 'discover', '-s', 'tests', '-p', filename])
        finally:
            json.dump(durations, report_file)


def run_tests(filename, report, bounded=False):
    env = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'}
    if bounded:
        args = [__file__, '--bounded-module', filename]
        env[BUDGET_VARIABLE] = str(BOUNDED_ACTIVE)
    elif report is None:
        args = ['-m', 'unittest', 'discover', '-s', 'tests', '-p', filename]
    else:
        args = [__file__, '--profile-module', filename, str(report)]
    started = time.perf_counter()
    result = subprocess.run(
        [sys.executable, *args], cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    return result, time.perf_counter() - started


def stdout_text(text):
    encoding = sys.stdout.encoding
    if encoding:
        return text.encode(encoding, errors='backslashreplace').decode(encoding)
    return text


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('-j', '--jobs', type=int, default=8,
                        help='maximum concurrent test modules (default: up to 8, capped at the CPU count)')
    parser.add_argument('--shard', nargs=2, type=int, metavar=('INDEX', 'COUNT'),
                        help='run part INDEX of COUNT (one-based)')
    parser.add_argument('--timings', action='store_true',
                        help='report the ten slowest test cases and modules')
    parser.add_argument('--bounded-internal', action='store_true',
                        help=f'local two-job budget: with --jobs 1, cap concurrent work inside each module at '
                             f'{BOUNDED_ACTIVE} and report registered wider stress tests as not run')
    parser.add_argument('--profile-module', nargs=2, help=argparse.SUPPRESS)
    parser.add_argument('--bounded-module', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.profile_module:
        profile_module(*args.profile_module)
        return
    if args.bounded_module:
        bounded_module(args.bounded_module)
        return
    if args.jobs < 1:
        parser.error('--jobs must be positive')
    if args.bounded_internal and (args.jobs != 1 or args.timings):
        parser.error('--bounded-internal requires --jobs 1 and no --timings')

    # CLI and hook tests start thousands of interpreters with bytecode writes
    # disabled. They can still read these source-validated, checkout-local caches.
    for directory in (ROOT / 'scripts', ROOT / 'template/.claude/scripts'):
        if not compileall.compile_dir(directory, quiet=1, maxlevels=0, force=True,
                                      invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH):
            return 1

    # One discovery per distinct basename also picks up names repeated in
    # unittest-discoverable subpackages. Start larger modules early.
    sizes = {}
    for path in (ROOT / 'tests').rglob(PATTERN):
        sizes[path.name] = sizes.get(path.name, 0) + path.stat().st_size
    if not sizes:
        parser.error(f'no tests matched {PATTERN}')

    # These modules exercise a large install/rollback matrix even though
    # their test files are short. Starting them late leaves other cores idle.
    install_matrices = {'v3_line_endings_test.py', 'v3_update_test.py', 'v3_homepage_policy_test.py'}
    order = sorted(sizes, key=lambda name: (name in install_matrices, sizes[name]), reverse=True)
    index, count = args.shard or (1, 1)
    if not 1 <= index <= count <= len(order):
        parser.error('--shard requires 1 <= INDEX <= COUNT <= number of modules')
    # Membership depends only on basenames, irrespective of checkout line endings.
    members = set(sorted(sizes)[index - 1::count])
    order = [name for name in order if name in members]
    jobs = min(args.jobs, os.cpu_count() or 1, len(order))
    started = time.monotonic()
    failed = []
    selection = f'{len(order)} test modules'
    if args.shard:
        selection = f'{len(order)} of {len(sizes)} test modules (shard {index}/{count})'
    print(f'Running {selection} with up to {jobs} workers', flush=True)
    module_times = []
    test_times = []
    if args.timings:
        print(f'Python {sys.version.split()[0]}, CPUs={os.cpu_count()}, '
              f'temp={stdout_text(tempfile.gettempdir())}', flush=True)
    report_dir = tempfile.TemporaryDirectory() if args.timings else nullcontext()
    with report_dir as tmp, ThreadPoolExecutor(max_workers=jobs) as pool:
        reports = {name: Path(tmp) / (name + '.json') if args.timings else None for name in order}
        pending = {pool.submit(run_tests, name, reports[name], args.bounded_internal): name for name in order}
        try:
            for future in as_completed(pending):
                name = pending[future]
                result, elapsed = future.result()
                failed_module = result.returncode != 0
                print(f'\n[{stdout_text(name)}]', flush=True)
                sys.stdout.buffer.write(result.stdout)
                sys.stdout.buffer.flush()
                if args.timings:
                    module_times.append((elapsed, name))
                    report = reports[name]
                    try:
                        timings = json.loads(report.read_text(encoding='utf-8'))
                        if not isinstance(timings, list) or any(
                            not isinstance(row, list) or len(row) != 2
                            or type(row[0]) not in (int, float) or not math.isfinite(row[0]) or row[0] < 0
                            or not isinstance(row[1], str)
                            for row in timings
                        ):
                            raise ValueError('expected a list of duration and test ID pairs')
                        test_times.extend(timings)
                    except (OSError, ValueError, OverflowError, RecursionError) as exc:
                        print(f'Could not read timings for {name}: {exc}', file=sys.stderr, flush=True)
                        failed_module = True
                if failed_module:
                    failed.append(name)
        except KeyboardInterrupt:
            for future in pending:
                future.cancel()
            raise
    if args.timings:
        for label, timings in [('module', module_times), ('test', test_times)]:
            for seconds, name in sorted(timings, reverse=True)[:10]:
                print(f'{label} {seconds:7.2f}s {stdout_text(name)}')
        print(f'Tests over 10s: {sum(seconds > 10 for seconds, _ in test_times)}')
    if args.bounded_internal:
        stems = {Path(name).stem for name in order}
        not_run = sorted(test_id for test_id in BOUNDED_STRESS if test_id.split('.', 1)[0] in stems)
        for test_id in not_run:
            print(f'Çalıştırılmadı: {test_id} ({BOUNDED_STRESS[test_id]})')
        print(f'Bounded run: {len(not_run)} stress tests not run; wide stress acceptance stays open')
    print(f'\n{len(order)} test modules, {len(failed)} failed in {time.monotonic() - started:.1f}s')
    if failed:
        print('Failed: ' + stdout_text(', '.join(sorted(failed))))
    return int(bool(failed))


if __name__ == '__main__':
    sys.exit(main())
