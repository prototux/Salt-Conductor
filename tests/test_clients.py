"""The salt-api and OpenBao clients, against fake HTTP answers."""

import json

import pytest
import requests
from urllib3.exceptions import ReadTimeoutError

from salt_conductor.openbao import OpenBao, OpenBaoError
from salt_conductor.saltapi import SaltAPI


class Response:
    def __init__(self, status=200, body=None, lines=()):
        self.status_code = status
        self.content = json.dumps(body or {}).encode()
        self.text = self.content.decode()
        self.lines = lines

    def json(self):
        return json.loads(self.content)

    def raise_for_status(self):
        pass

    def close(self):
        pass

    def iter_lines(self, decode_unicode):
        for line in self.lines:
            if isinstance(line, Exception):
                raise line
            yield line


@pytest.fixture
def bao():
    client = OpenBao("http://bao", "token")
    client.requests = []
    client.answers = {("GET", "sys/mounts"): Response(body={"data": {
        "secret/": {"type": "kv", "options": {"version": "2"}}}})}

    def request(method, url, **kwargs):
        path = url.removeprefix("http://bao/v1/")
        client.requests.append((method, path))
        return client.answers.get((method, path), Response(404, {"errors": []}))

    client.http.request = request
    return client


def test_writing_to_a_missing_mount_is_an_error(bao):
    with pytest.raises(OpenBaoError, match="404"):
        bao.write("typo", "path", {"a": "b"})
    with pytest.raises(OpenBaoError):
        bao.delete("typo", "path")


def test_reading_a_missing_secret(bao):
    assert bao.read("secret", "nothing") is None
    assert bao.list("secret", "nothing") == []


def test_new_mounts_are_noticed(bao):
    bao.kv_mounts()
    bao.answers["GET", "sys/mounts"] = Response(body={"data": {"new/": {"type": "kv", "options": {"version": "2"}}}})
    bao.answers["POST", "new/data/a"] = Response()
    bao.write("new", "a", {"k": "v"})


def test_paths_are_quoted(bao):
    bao.read("secret", "a b?c#d")
    assert bao.requests[-1] == ("GET", "secret/data/a%20b%3Fc%23d")


def events(*lines):
    client = SaltAPI("http://salt")
    client.http.get = lambda *args, **kwargs: Response(lines=lines)
    return client.events("token")


def test_silent_event_bus_ends_the_stream_cleanly():
    timeout = requests.ConnectionError(ReadTimeoutError(None, "/events", "Read timed out."))
    assert list(events('data: {"tag": "a", "data": {}}', timeout)) == [{"tag": "a", "data": {}}]


def test_lost_event_bus_is_an_error():
    with pytest.raises(requests.ConnectionError):
        list(events(requests.ConnectionError("reset")))
