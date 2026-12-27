import json
from http.server import HTTPServer
from threading import Thread
from urllib.request import Request, urlopen

from monitoring.channel import Receiver


def test_alert_cycle(capsys):
    with HTTPServer(("127.0.0.1", 0), Receiver) as server:
        server.timeout = 3
        for state in ("firing", "resolved"):
            alert = {"labels": {"alertname": "ScoringUnavailable", "namespace": "scoring-local"},
                     "status": state, "startsAt": "t1", "endsAt": "t2"}
            thread = Thread(target=server.handle_request, daemon=True)
            thread.start()
            url = f"http://127.0.0.1:{server.server_port}/alerts"
            with urlopen(Request(url, json.dumps({"alerts": [alert]}).encode()), timeout=3) as reply:
                assert reply.status == 204
            thread.join(3)
            assert json.loads(capsys.readouterr().out) == {
                "state": state, "alert": "ScoringUnavailable", "namespace": "scoring-local",
                "start": "t1", "end": "t2"}
