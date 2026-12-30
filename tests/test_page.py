import re

from fastapi.testclient import TestClient

from app.csv_file import parse
from app.main import app

page = TestClient(app)


def test_page_loads_with_everything_it_needs():
    response = page.get("/")

    assert response.status_code == 200
    assert "default-src 'self'" in response.headers["Content-Security-Policy"]
    files = set(re.findall(r'(?:src|href)="(/static/[^"]+)"', response.text))
    assert files
    assert all(page.get(file).status_code == 200 for file in files)


def test_browsers_check_for_a_new_version():
    for path in ("/", "/static/app.js", "/static/style.css"):
        response = page.get(path)
        assert response.headers["Cache-Control"] == "no-cache"


def test_example_file_is_valid():
    assert parse(page.get("/static/example.csv").content, max_rows=20, max_length=255).valid
