import socket
import socketserver
import threading
import time

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from salt_conductor import db


def test_transaction_rolls_back(app):
    with pytest.raises(RuntimeError), db.transaction():
        db.execute("INSERT INTO jids VALUES ('1', '{}')")
        assert db.query("SELECT jid FROM jids") == [{"jid": "1"}]
        raise RuntimeError
    assert db.query("SELECT jid FROM jids") == []


class Forwarder(socketserver.BaseRequestHandler):
    """Stands for a database that starts after Salt Conductor."""

    def handle(self):
        with socket.create_connection(self.server.target) as upstream:
            threading.Thread(target=self.copy, args=(upstream, self.request), daemon=True).start()
            self.copy(self.request, upstream)

    @staticmethod
    def copy(src, dst):
        try:
            while data := src.recv(65536):
                dst.sendall(data)
        except OSError:
            pass


def test_recovers_when_the_database_starts_later(app, viewer, monkeypatch):
    info = conninfo_to_dict(app.config["DATABASE_URL"])
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Forwarder, bind_and_activate=False)
    server.daemon_threads = True
    server.target = (info.get("host", "localhost"), int(info.get("port", 5432)))
    server.server_bind()  # reserves the port, but refuses connections until server_activate()
    monkeypatch.setenv("CONDUCTOR_DB_TIMEOUT", "1")
    monkeypatch.setattr(db, "_pool", None)
    monkeypatch.setattr(db, "_schema_applied", False)

    class LateApp:
        config = {"DATABASE_URL": make_conninfo(app.config["DATABASE_URL"], host="127.0.0.1",
                                                port=server.server_address[1])}

    db.init_db(LateApp)
    try:
        assert not db.available()
        with pytest.raises(psycopg.OperationalError):
            db.query("SELECT 1")
        page = viewer.get("/")
        assert page.status_code == 503
        assert "Database unavailable" in page.text
        assert viewer.get("/api/minions").json["error"]
        assert app.test_client().get("/healthz").status_code == 503

        server.server_activate()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        deadline = time.time() + 20
        while not db.available() and time.time() < deadline:
            time.sleep(0.2)
        assert db.available()
        assert db._schema_applied
        assert viewer.get("/").status_code == 200
    finally:
        db._pool.close()
        server.shutdown()
        server.server_close()
