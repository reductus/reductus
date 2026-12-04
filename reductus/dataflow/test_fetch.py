from types import SimpleNamespace

import pytest

from reductus.dataflow import calc, fetch
from reductus.dataflow.cache import CacheManager
from reductus.dataflow.fakeredis import MemoryCache


def test_raw_file_cache_keeps_data_sources_separate(monkeypatch):
    requests = pytest.importorskip("requests")
    cache = CacheManager()
    cache._cache = MemoryCache()
    cache._file_cache = MemoryCache()
    monkeypatch.setattr(fetch, "get_cache", lambda: cache)
    first_url = "https://regular.example.invalid/"
    second_url = "https://ancillary.example.invalid/"
    monkeypatch.setattr(fetch, "DATA_SOURCES", [
        {"name": "regular", "url": first_url},
        {"name": "ancillary", "url": second_url},
    ])
    path = "experiment/scan.nxz.cgd"
    content = {first_url + path: b"regular run", second_url + path: b"ancillary run"}
    fetched = []

    def get(url, *, verify):
        fetched.append(url)
        response = requests.Response()
        response.status_code = 200
        response.headers["last-modified"] = "Fri, 04 Oct 2024 00:00:00 GMT"
        response._content = content[url]
        response._content_consumed = True
        return response

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(fetch, "DEFAULT_DATA_SOURCE", "regular")
    same_path = {"path": path, "mtime": 1728000000}
    regular = dict(same_path, source="regular")
    ancillary = dict(same_path, source="ancillary")
    assert fetch.url_get(regular) == b"regular run"
    assert fetch.url_get(same_path) == b"regular run"
    assert fetch.url_get(ancillary) == b"ancillary run"
    assert fetch.url_get(dict(regular, entries=["second"])) == b"regular run"
    assert fetch.url_get(ancillary) == b"ancillary run"
    assert fetched == [first_url + path, second_url + path]


@pytest.mark.parametrize("datatype", ["fileinfo", "str"])
def test_source_cache_upgrade_invalidates_only_file_modules(monkeypatch, datatype):
    module = {"module": "example.load", "config": {"files": [{"path": "run.dat"}]}}
    definition = SimpleNamespace(version="0.1", fields=[{"datatype": datatype}])
    monkeypatch.setattr(calc, "lookup_module", lambda name: definition)
    old_key = calc.generate_fingerprint([
        module["module"], definition.version, str(calc._format_ordered(module["config"]))
    ])
    new_key = calc.fingerprint_node(module, {}, [])
    assert (new_key != old_key) == (datatype == "fileinfo")
