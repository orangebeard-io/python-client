import threading
import time
from datetime import datetime

import pytest

from orangebeard.OrangebeardClient import OrangebeardClient
from orangebeard.entity.FinishTestRun import FinishTestRun
from orangebeard.entity.StartTestRun import StartTestRun
from orangebeard.entity.TestRunState import TestRunState
from tests.conftest import TOKEN

JSON = 'application/json'
RUN = '22222222-2222-2222-2222-222222222222'


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch):
    monkeypatch.setattr(OrangebeardClient, '_STATE_RETRY_DELAY', 0.01)


@pytest.mark.parametrize('state', ['RUNNING', 'FINISHED', 'PROCESSED', 'UNKNOWN'])
def test_every_state_is_understood(make_client, server, state):
    server.state_responses = [(200, f'{{"state":"{state}","extra":1}}', JSON)]

    assert make_client().get_test_run_state(RUN) == TestRunState(state)
    assert server.paths() == [('GET', f'test-run/state/{RUN}')]
    assert server.requests[0]['authorization'] == f'Bearer {TOKEN}'


@pytest.mark.parametrize('body', ['', '{"state":"SOMETHING_NEW"}', '{"state":1}', '{"state":["RUNNING"]}', '{}', 'null',
                                  '[1,2', '<html>gateway</html>'],
                         ids=['empty', 'new state', 'number', 'list', 'no state', 'null', 'broken json', 'html'])
def test_an_unusable_answer_is_none(make_client, server, body):
    server.state_responses = [(200, body, 'text/html' if body.startswith('<') else JSON)]

    assert make_client().get_test_run_state(RUN) is None


@pytest.mark.parametrize('status', [400, 401, 403, 404])
def test_an_older_server_or_missing_access_is_none_and_reporting_goes_on(make_client, server, status):
    server.state_responses = [(status, '', JSON)]
    client = make_client()

    assert client.get_test_run_state(RUN) is None
    assert len(server.requests) == 1  # not retried

    run = client.start_test_run(StartTestRun('set', datetime.now(), 'desc', []))
    client.finish_test_run(run, FinishTestRun(datetime.now()))
    assert len(server.of('/test-run/start')) == 1


def test_a_server_error_is_retried(make_client, server):
    server.state_responses = [(503, '', JSON), (500, '', JSON), (200, '{"state":"RUNNING"}', JSON)]

    assert make_client().get_test_run_state(RUN) == TestRunState.RUNNING


def test_a_slow_answer_is_given_up_at_the_deadline(make_client, server, monkeypatch):
    monkeypatch.setattr(OrangebeardClient, '_STATE_TIMEOUT', 0.2)
    server.delay = 3
    started = time.monotonic()

    assert make_client().get_test_run_state(RUN) is None
    assert time.monotonic() - started < 1.5


def test_an_unreachable_server_is_given_up_at_the_deadline(monkeypatch):
    monkeypatch.setattr(OrangebeardClient, '_STATE_TIMEOUT', 0.2)
    client = OrangebeardClient(endpoint='http://127.0.0.1:1', access_token=TOKEN, project_name='proj')
    started = time.monotonic()

    try:
        assert client.get_test_run_state(RUN) is None
        assert time.monotonic() - started < 1.5
    finally:
        client.close()


def test_closing_the_client_during_a_lookup_does_not_block_the_caller(make_client, server, monkeypatch):
    monkeypatch.setattr(OrangebeardClient, '_STATE_TIMEOUT', 1)
    server.delay = 3
    client = make_client()
    answers = []
    lookup = threading.Thread(target=lambda: answers.append(client.get_test_run_state(RUN)), daemon=True)

    lookup.start()
    time.sleep(0.2)
    client.close()
    lookup.join(3)

    assert answers == [None]


def test_a_closed_client_answers_none(make_client):
    client = make_client()
    client.close()

    assert client.get_test_run_state(RUN) is None
