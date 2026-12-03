from uuid import UUID

import pytest

from orangebeard.OrangebeardClient import OrangebeardClient
from orangebeard.config import AutoConfig
from tests.conftest import TOKEN
from tests.test_background_loop import run_rf_like_sequence

PERSONAL_TOKEN = 'obp_Abc123-def_456'


def authorizations(server):
    return {request['authorization'] for request in server.requests}


@pytest.mark.parametrize('token', [PERSONAL_TOKEN, TOKEN, UUID(TOKEN)], ids=['personal', 'uuid string', 'UUID'])
def test_every_request_carries_the_access_token(server, token):
    client = OrangebeardClient(endpoint=server.url, access_token=token, project_name='proj')
    run_rf_like_sequence(client)  # includes an attachment, which builds its own headers

    assert server.of('/attachment')
    assert authorizations(server) == {f'Bearer {token}'}


def test_a_personal_access_token_from_the_environment_is_used(server, tmp_path, monkeypatch):
    monkeypatch.setenv('ORANGEBEARD_ENDPOINT', server.url)
    monkeypatch.setenv('ORANGEBEARD_PROJECT', 'proj')
    monkeypatch.setenv('ORANGEBEARD_TOKEN', PERSONAL_TOKEN)
    monkeypatch.delenv('ORANGEBEARD_TESTRUN_UUID', raising=False)

    client = OrangebeardClient(orangebeard_config=AutoConfig.get_config(str(tmp_path)))
    run_rf_like_sequence(client, with_attachment=False)

    assert authorizations(server) == {f'Bearer {PERSONAL_TOKEN}'}
