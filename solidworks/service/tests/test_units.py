from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

import attrs
import pytest

from formlabs_sw_service import transform as T
from formlabs_sw_service.db import MIGRATIONS, Database
from formlabs_sw_service.http_api import make_server
from formlabs_sw_service.keys import build_key, normalize_layer, setting_fingerprint, source_identity_key
from formlabs_sw_service.pathsafe import resolve_inside


def test_layer_normalisation():
    assert normalize_layer(0.1000004) == normalize_layer("0.1") == "0.100"
    assert normalize_layer("adaptive") == "ADAPTIVE"


def test_custom_setting_hash_in_key():
    a = build_key("F", "M", 0.1, setting_fingerprint("CUSTOM", {"x": 1}))
    b = build_key("F", "M", 0.1, setting_fingerprint("CUSTOM", {"x": 2}))
    assert a != b and build_key("F", "M", 0.1, "DEFAULT").endswith("|DEFAULT")


def test_identity_key_case_and_slash_insensitive():
    assert source_identity_key("C:\\A\\p.sldprt", "d", "1") == source_identity_key("c:/a/p.sldprt", "d", "1")


def test_path_traversal_blocked(tmp_path):
    (tmp_path / "ok").mkdir()
    assert resolve_inside(tmp_path, "ok")
    with pytest.raises(Exception):
        resolve_inside(tmp_path, "../x")


def test_transform_rotations():
    p = T.apply(T.rotation("z", 90), (1, 0, 0))
    assert p == pytest.approx((0, 1, 0), abs=1e-9)
    m = T.multiply(T.translation(5, 0, 0), T.rotation("x", 45))
    inv = T.invert_rigid(m)
    ident = T.multiply(m, inv)
    assert all(ident[i][j] == pytest.approx(1.0 if i == j else 0.0, abs=1e-9) for i in range(4) for j in range(4))
    T.validate_rigid(m)


@pytest.mark.parametrize("bad", ["scale", "mirror"])
def test_validate_rigid_rejects(bad):
    m = T.identity()
    m[0][0] = 2.0 if bad == "scale" else -1.0
    with pytest.raises(ValueError):
        T.validate_rigid(m)


def test_db_migrations_versioned(tmp_path):
    db = Database(tmp_path / "x.db")
    assert db.schema_version == len(MIGRATIONS)
    db.close()
    assert Database(tmp_path / "x.db").schema_version == len(MIGRATIONS)


def _call(url, token, body=None, method="GET"):
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def test_http_requires_token_and_runs_async_send(svc, make_req):
    server = make_server(svc, "s3cret")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        assert _call(base + "/health", None)[0] == 401
        assert _call(base + "/health", "wrong")[0] == 401
        assert _call(base + "/health", "s3cret")[0] == 200
        req = make_req()
        body = attrs.asdict(req)
        body["lock_mode"] = "LOCKED_ROTATION_FREE_TRANSLATION"
        code, res = _call(base + "/send", "s3cret", body, "POST")
        assert code == 200
        for _ in range(50):
            _, op = _call(base + "/operation/" + res["operation_id"], "s3cret")
            if op["state"] != "RUNNING":
                break
            time.sleep(0.05)
        assert op["state"] == "SUCCEEDED" and op["result"]["action"] == "imported"
        assert _call(base + "/build/submit", "s3cret", {"build_id": "x", "printer": "p", "job_name": "j"}, "POST")[0] == 200
    finally:
        server.shutdown()


def test_server_refuses_non_loopback(svc):
    with pytest.raises(ValueError):
        make_server(svc, "t", host="0.0.0.0")


def test_sdk_adapter_auto_support_falls_back_to_nested_settings(monkeypatch):
    import sys
    import types

    if "formlabs_preform_api.models" not in sys.modules:
        pkg = types.ModuleType("formlabs_preform_api")
        models = types.ModuleType("formlabs_preform_api.models")
        models.ImportUnits = models.OnLayoutFailure = models.RepairBehavior = object
        monkeypatch.setitem(sys.modules, "formlabs_preform_api", pkg)
        monkeypatch.setitem(sys.modules, "formlabs_preform_api.models", models)
    if "formlabs_sdk" not in sys.modules:
        sdk = types.ModuleType("formlabs_sdk")
        sdk.PreFormApiError = type("PreFormApiError", (Exception,), {})
        monkeypatch.setitem(sys.modules, "formlabs_sdk", sdk)

    from formlabs_sw_service import errors
    from formlabs_sw_service.sdk_adapter import SdkAdapter

    class _FakePreform:
        def auto_support_models(self, **kw):
            raise errors.ServiceError(
                errors.PREFORM_API_ERROR,
                "JSON_SCHEMA_MATCH_ERROR: 'internal_supports_enabled'",
                api_code="JSON_SCHEMA_MATCH_ERROR",
            )

    posted: list[dict] = []

    class _Resp:
        status_code = 200
        headers = {"content-type": "application/json"}
        text = "{}"

        def json(self):
            return {}

    def _fake_post(url, *, params=None, json=None, timeout=None):
        posted.append({"url": url, "params": params, "json": json})
        return _Resp()

    import httpx

    monkeypatch.setattr(httpx, "post", _fake_post)
    adapter = SdkAdapter(_FakePreform(), port=44388)
    adapter.auto_support("sc-1", {"internal_supports_enabled": False, "only_minima": True}, ["m-1"])
    assert len(posted) == 1
    assert posted[0]["url"].endswith("/v1/scene/model/auto-support/")
    assert posted[0]["json"] == {
        "scene_id": "sc-1",
        "model_ids": ["m-1"],
        "only_minima": True,
        "settings": {"internal_supports_enabled": False},
    }
