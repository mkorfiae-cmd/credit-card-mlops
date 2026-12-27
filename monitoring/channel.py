import json
from http.server import BaseHTTPRequestHandler, HTTPServer


class Receiver(BaseHTTPRequestHandler):
    def do_POST(self):
        size = int(self.headers.get("Content-Length", 0))
        if self.path != "/alerts" or not 0 < size <= 1048576:
            return self.send_error(400)
        payload = json.loads(self.rfile.read(size))
        for alert in payload["alerts"]:
            labels = alert["labels"]
            print(json.dumps({"alert": labels["alertname"], "state": alert["status"],
                              "namespace": labels.get("namespace"), "start": alert["startsAt"],
                              "end": alert["endsAt"]}), flush=True)
        self.send_response(204)
        self.end_headers()


if __name__ == "__main__":
    HTTPServer(("0.0.0.0", 8080), Receiver).serve_forever()
