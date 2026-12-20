from __future__ import annotations

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from urllib.parse import urlsplit

from .graph import run_document
from .samples import load_samples

MAX_BODY = 1_048_576


def process_document(payload: object) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Expected a JSON object.")
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Enter document text or upload a UTF-8 text file.")
    if len(text.encode("utf-8")) > MAX_BODY:
        raise ValueError("Document must be smaller than 1 MB.")
    return run_document(text, doc_id="web-document")


class DocumentHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def respond(self, status: int, body: bytes, content_type: str):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def respond_json(self, status: int, data: object):
        self.respond(status, json.dumps(data).encode(), "application/json; charset=utf-8")

    def do_GET(self):
        if self.path == "/":
            self.respond(
                200,
                files("docpipeline").joinpath("index.html").read_bytes(),
                "text/html; charset=utf-8",
            )
        elif self.path == "/api/samples":
            self.respond_json(200, [{"id": d["id"], "text": d["text"]} for d in load_samples()])
        else:
            self.respond_json(404, {"error": "Not found."})

    def do_POST(self):
        if self.path != "/api/process":
            self.respond_json(404, {"error": "Not found."})
            return
        origin = self.headers.get("Origin")
        if origin and urlsplit(origin).netloc != self.headers.get("Host"):
            self.respond_json(403, {"error": "Cross-origin requests are not allowed."})
            return
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            self.respond_json(415, {"error": "Send application/json."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY:
                self.respond_json(413, {"error": "Request must be between 1 byte and 1 MB."})
                return
            payload = json.loads(self.rfile.read(length))
            result = process_document(payload)
        except (ValueError, UnicodeDecodeError):
            self.respond_json(
                400, {"error": "Invalid input. Provide non-empty UTF-8 document text."}
            )
            return
        except Exception:
            self.respond_json(500, {"error": "Processing failed. Please try again."})
            return
        self.respond_json(200, result)


def main():
    parser = argparse.ArgumentParser(description="Local document pipeline web interface")
    parser.add_argument("--port", type=int, default=8501)
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), DocumentHandler)
    server.daemon_threads = True
    print(f"Document workspace: http://127.0.0.1:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
