from __future__ import annotations

import argparse
import base64
import binascii
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .documents import extract_text, generate_report
from .graph import run_document
from .jobs import JobManager, JobStore, job_detail
from .samples import load_samples
from .transform import AzureConfig, azure_status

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

    def respond(self, status: int, body: bytes, content_type: str, filename: str | None = None):
        self.send_response(status)
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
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

    def local_request(self):
        host = self.headers.get("Host", "")
        allowed = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
        origin = self.headers.get("Origin")
        if host not in allowed or (origin and urlsplit(origin).netloc != host):
            self.respond_json(403, {"error": "Only same-origin localhost requests are allowed."})
            return False
        return True

    def job_request(self, payload=None):
        path = urlsplit(self.path)
        try:
            if path.path == "/api/config" and payload is None:
                self.respond_json(
                    200,
                    {
                        "azure": azure_status(),
                        "storage": "local SQLite; not encrypted",
                        "workers": 2,
                        "demo": "Offline preview, not AI rewriting",
                    },
                )
                return
            store = getattr(self.server, "jobs", None)
            if store is None:
                self.respond_json(503, {"error": "Job service is unavailable."})
                return
            if path.path == "/api/jobs":
                if payload is None:
                    offset = int(parse_qs(path.query).get("offset", ["0"])[0])
                    if offset < 0:
                        raise ValueError("Invalid offset.")
                    self.respond_json(200, store.listing(offset))
                else:
                    if payload.get("engine", "azure") == "azure":
                        AzureConfig.from_env()
                        if payload.get("azure_consent") is not True:
                            raise ValueError("Confirm that this document may be sent to Azure.")
                    job = store.create(payload)
                    self.server.manager.wake.set()
                    self.respond_json(202, {"id": job["id"], "status": job["status"]})
                return
            match = re.fullmatch(r"/api/jobs/([0-9a-f]{32})(/download|/action)?", path.path)
            if not match:
                raise KeyError
            job_id, operation = match.groups()
            if payload is None and operation == "/download":
                output_format = parse_qs(path.query).get("format", [None])[0]
                body, mime, filename = store.download(job_id, output_format)
                self.respond(200, body, mime, filename)
            elif payload is None and operation is None:
                self.respond_json(200, job_detail(store.get(job_id)))
            elif payload is not None and operation == "/action":
                job = store.action(job_id, payload.get("action"), payload.get("note", ""))
                self.server.manager.wake.set()
                self.respond_json(200, {"id": job["id"], "status": job["status"]})
            else:
                raise KeyError
        except KeyError:
            self.respond_json(404, {"error": "Job or endpoint not found."})
        except ValueError as error:
            self.respond_json(400, {"error": str(error)})
        except Exception:
            self.respond_json(500, {"error": "Job operation failed. Please try again."})

    def do_GET(self):
        if not self.local_request():
            return
        if self.path == "/transform":
            self.respond(
                200,
                files("docpipeline").joinpath("transform.html").read_bytes(),
                "text/html; charset=utf-8",
            )
        elif self.path.startswith(("/api/jobs", "/api/config")):
            self.job_request()
        elif self.path == "/":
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
        if not self.local_request():
            return
        if self.path not in {
            "/api/process",
            "/api/import",
            "/api/export",
            "/api/jobs",
        } and not re.fullmatch(r"/api/jobs/[0-9a-f]{32}/action", self.path):
            self.respond_json(404, {"error": "Not found."})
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
            if not isinstance(payload, dict):
                raise ValueError("Expected a JSON object.")
            if self.path.startswith("/api/jobs"):
                self.job_request(payload)
                return
            if self.path == "/api/import":
                name, encoded = payload.get("filename"), payload.get("data")
                if not isinstance(name, str) or not isinstance(encoded, str):
                    raise ValueError("Supply a filename and base64 file content.")
                try:
                    content = base64.b64decode(encoded, validate=True)
                except (binascii.Error, ValueError) as error:
                    raise ValueError("Invalid file encoding.") from error
                self.respond_json(200, {"text": extract_text(name, content)})
                return
            if self.path == "/api/export":
                output_format = payload.get("format")
                if output_format not in ("pdf", "docx"):
                    raise ValueError("Choose pdf or docx for report export.")
                body, mime = generate_report(process_document(payload), output_format)
                self.respond(200, body, mime, f"document-report.{output_format}")
                return
            result = process_document(payload)
        except (ValueError, UnicodeDecodeError) as error:
            self.respond_json(400, {"error": str(error)})
            return
        except Exception:
            self.respond_json(500, {"error": "Processing failed. Please try again."})
            return
        self.respond_json(200, result)


def main():
    parser = argparse.ArgumentParser(description="Local document pipeline web interface")
    parser.add_argument("--port", type=int, default=8501)
    parser.add_argument("--database", type=Path, default=Path(".local-data/jobs.sqlite3"))
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), DocumentHandler)
    server.daemon_threads = True
    server.jobs = JobStore(args.database)
    server.manager = JobManager(server.jobs)
    print(f"Document workspace: http://127.0.0.1:{args.port}", flush=True)
    print(f"Transformation workspace: http://127.0.0.1:{args.port}/transform", flush=True)
    print("Job content is stored locally in SQLite. Use one server per database.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.manager.close()
        server.server_close()


if __name__ == "__main__":
    main()
