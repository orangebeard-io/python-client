"""Reporting to an Orangebeard that cannot be reached must end soon, and must not keep the tests waiting."""
import asyncio
import time

import pytest

from orangebeard.OrangebeardClient import OrangebeardClient
from orangebeard.entity.FinishTestRun import FinishTestRun
from orangebeard.entity.FinishTestRunResult import FinishTestRunStatus
from orangebeard.entity.StartSuite import StartSuite
from orangebeard.entity.StartTest import StartTest
from orangebeard.entity.StartTestRun import StartTestRun
from orangebeard.entity.TestType import TestType as Kind
from tests.conftest import TOKEN
from tests.test_background_loop import NOW, run_rf_like_sequence


@pytest.fixture(autouse=True)
def short_waits(monkeypatch):
    monkeypatch.setattr(OrangebeardClient, '_READ_TIMEOUT', 0.3)
    monkeypatch.setattr(OrangebeardClient, '_ATTACHMENT_TIMEOUT', 0.3)
    monkeypatch.setattr(OrangebeardClient, '_RETRY_DELAY', 0.05)


def test_a_server_that_never_answers_ends_with_the_start_of_the_run(server, make_client):
    server.delay = 20
    client = make_client()
    started = time.monotonic()

    run_rf_like_sequence(client)

    assert time.monotonic() - started < 5
    # Once: the server may have started a run without telling, a second request would start another one
    assert server.paths() == [('POST', 'test-run/start')]


def test_a_run_that_could_not_be_started_because_of_a_timeout_says_so(server, make_client):
    server.delay = 20
    client = make_client()
    run = client.start_test_run(StartTestRun('set', NOW, 'desc'))

    assert client.finish_test_run(run, FinishTestRun(NOW)).status == FinishTestRunStatus.NOT_STARTED


def test_a_server_that_stops_answering_during_the_run_does_not_hold_up_the_end(server, make_client):
    client = make_client()
    run = client.start_test_run(StartTestRun('set', NOW, 'desc'))
    suite = client.start_suite(StartSuite(run, ['S']))[-1]
    client.flush_logs()
    server.delay = 20
    started = time.monotonic()

    for i in range(1500):  # far more than the connections the client opens at the same time
        client.start_test(StartTest(run, suite, f't{i}', NOW, Kind.TEST))
    client.finish_test_run(run, FinishTestRun(NOW))

    assert time.monotonic() - started < 8
    assert len(server.of('/test/start')) <= 600  # the others were not sent anymore


def test_one_slow_answer_does_not_end_the_reporting(server, make_client):
    client = make_client()
    run = client.start_test_run(StartTestRun('set', NOW, 'desc'))
    suite = client.start_suite(StartSuite(run, ['S']))[-1]
    client.flush_logs()
    server.delay = 20
    client.start_test(StartTest(run, suite, 'slow', NOW, Kind.TEST))
    client.flush_logs()
    server.delay = 0

    client.start_test(StartTest(run, suite, 'next', NOW, Kind.TEST))
    client.finish_test_run(run, FinishTestRun(NOW))

    assert [r['body']['testName'] for r in server.of('/test/start')] == ['slow', 'next']
    assert server.paths()[-1][1].startswith('test-run/finish/')


def test_a_finish_that_times_out_is_sent_again(server, make_client):
    client = make_client()
    run = client.start_test_run(StartTestRun('set', NOW, 'desc'))
    client.flush_logs()
    server.delays = [20]

    client.finish_test_run(run, FinishTestRun(NOW))

    assert len([p for p in server.paths() if p[1].startswith('test-run/finish/')]) == 2


def test_no_pause_after_the_last_attempt(monkeypatch):
    monkeypatch.setattr(OrangebeardClient, '_RETRY_DELAY', 0.4)
    client = OrangebeardClient(endpoint='http://127.0.0.1:1', access_token=TOKEN, project_name='proj')
    pauses = []
    real_sleep = asyncio.sleep

    async def sleep(seconds, *args):
        pauses.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, 'sleep', sleep)
    run = client.start_test_run(StartTestRun('set', NOW, 'desc'))
    client.finish_test_run(run, FinishTestRun(NOW))
    monkeypatch.undo()

    assert [p for p in pauses if p >= 0.4] == [0.4, 0.8, 1.6]
