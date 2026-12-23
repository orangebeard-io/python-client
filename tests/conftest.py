import os

import pytest

from orangebeard.OrangebeardClient import OrangebeardClient
from tests.fake_server import FakeOrangebeardServer

TOKEN = '11111111-1111-1111-1111-111111111111'


@pytest.fixture(autouse=True)
def hide_orangebeard_variables(monkeypatch):
    """
    The pipeline sets these for the pytest plugin that reports these tests. The tests must not see them: they would
    change the configuration under test, and add the runs that the tests make up to the real run info file.
    """
    for name in list(os.environ):
        if name.upper().startswith('ORANGEBEARD_'):
            monkeypatch.delenv(name)


@pytest.fixture
def server():
    srv = FakeOrangebeardServer().start()
    yield srv
    srv.stop()


@pytest.fixture
def make_client(server):
    clients = []

    def factory(**kwargs):
        client = OrangebeardClient(endpoint=server.url, access_token=TOKEN, project_name='proj', **kwargs)
        clients.append(client)
        return client

    yield factory
    for c in clients:
        if hasattr(c, 'close'):
            c.close()
