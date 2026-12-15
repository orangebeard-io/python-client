import asyncio
import json
from datetime import datetime

import pytest

from orangebeard.OrangebeardClient import OrangebeardClient
from orangebeard.entity.FinishTestRun import FinishTestRun
from orangebeard.entity.FinishTestRunResult import FinishTestRunStatus, FinishTestRunResult
from orangebeard.entity.StartTestRun import StartTestRun
from tests.conftest import TOKEN

JSON = 'application/json'


@pytest.fixture
def run_info(tmp_path, monkeypatch):
    path = tmp_path / 'run-info.jsonl'
    monkeypatch.setenv('ORANGEBEARD_RUN_INFO_FILE', str(path))
    return path


def lines(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def finish(client, server, response):
    server.finish_response = response
    run = client.start_test_run(StartTestRun('set', datetime.now(), 'desc', []))
    return client.finish_test_run(run, FinishTestRun(datetime.now()))


def test_an_accepted_finish_gives_the_id_and_a_link(make_client, server, run_info, capsys):
    result = finish(make_client(), server, (200, '{"testRunUUID":"x","testRunId":1234,"status":"ACCEPTED"}', JSON))

    assert result.status == FinishTestRunStatus.ACCEPTED
    assert result.test_run_id == 1234
    assert result.url == f'{server.url}/p/proj/test-results/1234'
    assert f'recorded: {server.url}/p/proj/test-results/1234' in capsys.readouterr().out


@pytest.mark.parametrize('status', ['QUEUED', 'ALREADY_FINISHED', 'NOT_FOUND'])
def test_every_server_status_is_understood(make_client, server, run_info, status):
    result = finish(make_client(), server, (200, json.dumps({'testRunId': None, 'status': status}), JSON))

    assert result.status == FinishTestRunStatus(status)


def test_not_found_is_a_warning_not_an_error(make_client, server, run_info, capsys):
    result = finish(make_client(), server, (200, '{"status":"NOT_FOUND"}', JSON))

    assert result.status == FinishTestRunStatus.NOT_FOUND
    assert 'WARNING' in capsys.readouterr().out


def test_an_empty_body_from_an_older_server_is_unknown(make_client, server, run_info):
    assert finish(make_client(), server, (204, '', JSON)).status == FinishTestRunStatus.UNKNOWN


@pytest.mark.parametrize('body', ['{"status":"SOMETHING_NEW","testRunId":9,"extra":{"a":1}}',
                                  '<html>gateway</html>', '[1,2', '"just a string"', '[1]',
                                  '{"status":"NOT_STARTED"}'])
def test_unusable_answers_are_unknown_without_raising(make_client, server, run_info, body):
    assert finish(make_client(), server, (200, body, JSON)).status == FinishTestRunStatus.UNKNOWN


def test_unknown_fields_are_ignored(make_client, server, run_info):
    result = finish(make_client(), server, (200, '{"status":"ACCEPTED","testRunId":9,"extra":{"a":1}}', JSON))

    assert result.status == FinishTestRunStatus.ACCEPTED


def test_the_project_name_is_encoded_in_the_link():
    result = FinishTestRunResult.from_response(None, {'status': 'ACCEPTED', 'testRunId': 3},
                                               'https://x.test/acme/', 'my project')

    assert result.url == 'https://x.test/acme/p/my%20project/test-results/3'


def test_nothing_is_written_when_the_variable_is_not_set(make_client, server, tmp_path, monkeypatch):
    monkeypatch.delenv('ORANGEBEARD_RUN_INFO_FILE', raising=False)

    finish(make_client(), server, (200, '{"testRunId":1,"status":"ACCEPTED"}', JSON))

    assert list(tmp_path.iterdir()) == []


def test_a_line_is_appended_per_run_with_the_documented_keys(make_client, server, run_info):
    finish(make_client(), server, (200, '{"testRunId":1,"status":"ACCEPTED"}', JSON))
    finish(make_client(), server, (200, '{"status":"NOT_FOUND"}', JSON))

    written = lines(run_info)
    assert len(written) == 2
    assert list(written[0].keys()) == ['testRunUUID', 'testRunId', 'status', 'url', 'project', 'endpoint']
    assert written[0]['testRunId'] == 1
    assert written[0]['status'] == 'ACCEPTED'
    assert written[0]['project'] == 'proj'
    assert written[0]['endpoint'] == server.url
    assert written[1]['status'] == 'NOT_FOUND'


def test_a_run_info_file_that_cannot_be_written_does_not_break_the_finish(make_client, server, tmp_path, monkeypatch):
    monkeypatch.setenv('ORANGEBEARD_RUN_INFO_FILE', str(tmp_path / 'missing-dir' / 'run-info.jsonl'))

    result = finish(make_client(), server, (200, '{"testRunId":1,"status":"ACCEPTED"}', JSON))

    assert result.status == FinishTestRunStatus.ACCEPTED


def test_a_failing_finish_writes_no_line(make_client, server, run_info, monkeypatch):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, 'sleep', lambda delay, *a, **k: real_sleep(0))

    result = finish(make_client(), server, (500, 'boom', 'text/plain'))

    assert result.status == FinishTestRunStatus.UNKNOWN
    assert not run_info.exists()


def test_a_run_that_failed_to_start_is_recorded_as_not_started(make_client, server, run_info, monkeypatch):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, 'sleep', lambda delay, *a, **k: real_sleep(0))
    server.start_status = 401

    result = finish(make_client(), server, None)

    assert result.status == FinishTestRunStatus.NOT_STARTED
    assert server.of('/test-run/finish/') == [] and not [r for r in server.requests if '/finish/' in r['path']]
    (line,) = lines(run_info)
    assert line['status'] == 'NOT_STARTED'
    assert line['testRunUUID'] is None
    assert line['reason'] == 'HTTP 401'
    assert line['project'] == 'proj'
    assert TOKEN not in run_info.read_text()
