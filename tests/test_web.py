import json
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from threading import Thread

import pytest

from docpipeline.samples import load_samples
from docpipeline.web import DocumentHandler, process_document


@pytest.fixture
def client():
    server = ThreadingHTTPServer(("127.0.0.1", 0), DocumentHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    connection = HTTPConnection(*server.server_address, timeout=5)
    yield connection
    connection.close()
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.mark.parametrize("payload", [None, [], {}, {"text": "  "}, {"text": 123}])
def test_invalid_input(payload):
    with pytest.raises(ValueError):
        process_document(payload)


def test_oversized_document():
    with pytest.raises(ValueError):
        process_document({"text": "x" * 1_048_577})


def test_pipeline_sample():
    result = process_document({"text": load_samples()[0]["text"]})
    assert result["status"] == "ok"
    assert result["fields"]["patient_name"]


def test_frontend(client):
    client.request("GET", "/")
    response = client.getresponse()
    assert response.status == 200
    assert b"Document Workspace" in response.read()
    assert response.getheader("Cache-Control") == "no-store"


def test_samples_endpoint(client):
    client.request("GET", "/api/samples")
    response = client.getresponse()
    assert response.status == 200
    assert len(json.loads(response.read())) == len(load_samples())


def test_processing_endpoint(client):
    client.request(
        "POST", "/api/process", json.dumps({"text": load_samples()[0]["text"]}),
        {"Content-Type": "application/json"},
    )
    response = client.getresponse()
    assert response.status == 200
    assert json.loads(response.read())["status"] == "ok"


@pytest.mark.parametrize(
    ("body", "headers", "status"),
    [
        ("{}", {"Content-Type": "application/json"}, 400),
        ("{", {"Content-Type": "application/json"}, 400),
        ("{}", {"Content-Type": "text/plain"}, 415),
        ("{}", {"Content-Type": "application/json", "Origin": "https://example.com"}, 403),
        ("{}", {"Content-Type": "application/json", "Content-Length": "1048577"}, 413),
    ],
)
def test_bad_requests(client, body, headers, status):
    client.request("POST", "/api/process", body, headers)
    response = client.getresponse()
    assert response.status == status
    assert "error" in json.loads(response.read())


def test_not_found(client):
    client.request("GET", "/missing")
    response = client.getresponse()
    assert response.status == 404
    response.read()
