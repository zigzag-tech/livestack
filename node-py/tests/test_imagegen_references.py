"""`reference_images`: checked like a control image, asked for by need, never silently dropped."""
import base64
import copy
import hashlib
import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from livestack_node.imagegen import contract, worker
from livestack_node.imagegen.contract import satisfies, validate_request
from livestack_node.imagegen.gateway import create_app as create_gateway
from livestack_node.imagegen.runtime import FLUX2_IMAGE_MODEL
from test_imagegen_contract import _guided_request, _inpaint_request
from test_imagegen_gateway import _guided_body, _guided_call, _guided_result, setup  # noqa: F401
from test_imagegen_worker import (_attach_runtime, _capture_attach, _depth_config, _guided_body as _worker_body,
                                  _legacy_config, _nonblank, _runtime_metrics)

NEED = "max_reference_images>="
TOKENS = "max_image_tokens>="


def _picture(color=(200, 40, 40), size=(320, 256), format="PNG"):
    stream = io.BytesIO()
    Image.new("RGB", size, color).save(stream, format=format)
    data = stream.getvalue()
    return {"media_type": "image/png", "b64_json": base64.b64encode(data).decode(),
            "sha256": hashlib.sha256(data).hexdigest()}


# --- the request contract ---------------------------------------------------------------------------

def test_references_beside_a_depth_guide_are_kept_and_become_a_need():
    body = {**_guided_request(), "reference_images": [_picture(), _picture((0, 0, 255), (64, 512))]}
    out = validate_request(body)
    assert out["reference_images"] == body["reference_images"]
    assert out["control_image"] == body["control_image"]
    assert out["yakgrid_requires"][NEED] == 2 and out["yakgrid_requires"]["depth_guide"] is True
    # The worker validates again what the gateway validated.
    assert validate_request(out) == out


def test_references_do_not_need_a_depth_guide():
    out = validate_request({"prompt": "the same mug, on a beach", "reference_images": [_picture()]})
    assert out["yakgrid_requires"] == {"class": "imagegen", "task": "text_to_image", NEED: 1, TOKENS: 4096 + 320,
                                       "max_dimension>=": 1024}


def test_reference_allowance_counts_the_output_and_every_reference_before_routing():
    body = {"prompt": "use the same buildings", "width": 576, "height": 1024,
            "reference_images": [_picture(size=(432, 768)), _picture(size=(2048, 2048))]}
    need = validate_request(body)["yakgrid_requires"]
    assert need[TOKENS] == 2304 + 1296 + 4096
    for stated in (1, 9000):
        req = validate_request({**body, "yakgrid_requires": {TOKENS: stated}})
        assert req["yakgrid_requires"][TOKENS] == max(need[TOKENS], stated)
        assert validate_request(req) == req
    with pytest.raises(ValueError, match="max_image_tokens"):
        validate_request({**body, "yakgrid_requires": {TOKENS: True}})


def test_a_request_without_references_gains_nothing():
    for body in (_guided_request(), _inpaint_request(), {"prompt": "a mug"}):
        out = validate_request(body)
        assert "reference_images" not in out and NEED not in out["yakgrid_requires"] and TOKENS not in out["yakgrid_requires"]


def test_partial_reference_patches_use_whole_slots():
    out = validate_request({"prompt": "x", "reference_images": [_picture(size=(65, 97))]})
    assert out["yakgrid_requires"][TOKENS] == 4096 + 5 * 7


def test_a_caller_may_ask_for_a_larger_unit_but_not_a_smaller_one():
    def need(stated):
        return validate_request({"prompt": "x", "reference_images": [_picture()] * 2,
                                 "yakgrid_requires": {NEED: stated}})["yakgrid_requires"][NEED]
    assert need(4) == 4 and need(1) == 2
    for bad in (True, "2", 1.5, -1):
        with pytest.raises(ValueError, match="max_reference_images"):
            need(bad)


@pytest.mark.parametrize("references", [None, {}, [], "x", [_picture()] * 5])
def test_the_count_is_bounded(references):
    with pytest.raises(ValueError, match="1 to 4"):
        validate_request({"prompt": "x", "reference_images": references})


@pytest.mark.parametrize("change,message", [
    ({"sha256": "0" * 64}, r"reference_images\[1\] SHA-256 mismatch"),
    ({"sha256": "nope"}, r"reference_images\[1\]\.sha256"),
    ({"b64_json": "!!"}, r"reference_images\[1\]\.b64_json"),
    ({"media_type": "image/jpeg"}, r"reference_images\[1\]\.media_type"),
])
def test_each_reference_is_checked_and_named_in_the_error(change, message):
    with pytest.raises(ValueError, match=message):
        validate_request({"prompt": "x", "reference_images": [_picture(), {**_picture(), **change}]})


def test_a_jpeg_labelled_png_is_refused():
    with pytest.raises(ValueError, match="exactly one PNG"):
        validate_request({"prompt": "x", "reference_images": [_picture(format="JPEG")]})


@pytest.mark.parametrize("size,message", [((63, 200), "sides"), ((4097, 1024), "sides"), ((1024, 100), "aspect")])
def test_reference_sizes_the_pipeline_would_reject_are_refused_first(size, message):
    with pytest.raises(ValueError, match=message):
        validate_request({"prompt": "x", "reference_images": [_picture(size=size)]})


def test_the_total_size_is_bounded(monkeypatch):
    monkeypatch.setattr(contract, "MAX_REFERENCE_TOTAL_BYTES", 1000)
    one = len(base64.b64decode(_picture()["b64_json"]))
    assert one < 1000 < 3 * one
    validate_request({"prompt": "x", "reference_images": [_picture()]})
    with pytest.raises(ValueError, match="total decoded limit"):
        validate_request({"prompt": "x", "reference_images": [_picture()] * 3})


def test_tasks_that_cannot_use_references_refuse_them_by_name():
    with pytest.raises(ValueError, match="inpaint request takes no reference_images"):
        validate_request({**_inpaint_request(), "reference_images": [_picture()]})
    with pytest.raises(ValueError, match="upscale request takes no reference_images"):
        validate_request({"init_image": _picture(), "scale": 2, "reference_images": [_picture()]})


def test_only_a_unit_sized_for_that_many_references_satisfies_the_need():
    need = validate_request({"prompt": "x", "reference_images": [_picture()] * 2})["yakgrid_requires"]
    unit = {"class": "imagegen", "task": ["text_to_image", "inpaint"], "max_image_tokens": 4096 + 640,
            "max_dimension": 1024}
    assert satisfies({**unit, "max_reference_images": 2}, need)
    assert not satisfies({**unit, "max_reference_images": 2, "max_image_tokens": 4096}, need)
    assert not satisfies({**unit, "max_reference_images": 1}, need)
    assert not satisfies(unit, need)


# --- the gateway ------------------------------------------------------------------------------------

def _reference_call(calls, evidence):
    body = _guided_body()
    body["reference_images"] = [_picture(), _picture((0, 200, 0))]
    need = {**body["yakgrid_requires"], NEED: 2, TOKENS: body["width"] * body["height"] // 256 + 640}
    result = _guided_result(body)
    if evidence is not None:
        result["yakgrid"]["reference_images"] = evidence(body)
    inner = _guided_call({**body, "yakgrid_requires": need}, calls, result=result)

    def call(base, method, path, *args, **kwargs):
        answer = inner(base, method, path, *args, **kwargs)
        if path == "/fleet":
            attributes = answer["hosts"]["tower"]["nodes"][0]["units"][0]["attributes"]
            attributes.pop(NEED)
            attributes["max_reference_images"] = 2
            attributes["max_image_tokens"] = attributes.pop(TOKENS)
        return answer
    return body, call


def _post(config, call, body):
    return TestClient(create_gateway(config, call=call)).post(
        "/v1/images/generations", json=body, headers={"Authorization": "Bearer worker-secret"})


def test_the_gateway_admits_by_the_need_and_forwards_the_pictures(setup):  # noqa: F811
    calls = []
    body, call = _reference_call(calls, lambda b: {"image_sha256": [r["sha256"] for r in b["reference_images"]]})
    response = _post(setup[0], call, body)
    assert response.status_code == 200, response.text
    assert calls[0][3]["requires"][NEED] == 2
    assert calls[0][3]["requires"][TOKENS] == 1936
    assert calls[-1][3]["reference_images"] == body["reference_images"]


@pytest.mark.parametrize("evidence", [
    None,                                                                             # an older worker ignored them
    lambda b: {"image_sha256": [b["reference_images"][0]["sha256"]]},                  # used one of two
    lambda b: {"image_sha256": [r["sha256"] for r in b["reference_images"]][::-1]},    # in another order
    lambda b: "yes",
])
def test_a_picture_made_without_the_supplied_references_is_refused(setup, evidence):  # noqa: F811
    body, call = _reference_call([], evidence)
    response = _post(setup[0], call, body)
    assert response.status_code == 503 and "reference_images" in response.json()["detail"]


def test_bad_references_are_refused_before_admission(setup):  # noqa: F811
    calls = []
    body, call = _reference_call(calls, None)
    body["reference_images"][0]["sha256"] = "0" * 64
    assert _post(setup[0], call, body).status_code == 400 and calls == []


# --- the worker -------------------------------------------------------------------------------------

def _flux_config(tmp_path, **extra):
    config = _depth_config(tmp_path)
    depth = config["depth_guide"]
    raw = b'{"_class_name": "Flux2ControlTransformer2DModel"}'
    from pathlib import Path
    Path(depth["snapshot"], "config.json").write_bytes(raw)
    depth["config_sha256"] = hashlib.sha256(raw).hexdigest()
    config.update(model=FLUX2_IMAGE_MODEL, unit="flux_2_dev_depth_int8", quantization="int8", params_b=32, **extra)
    return config


def test_a_unit_says_how_many_references_it_is_sized_for(tmp_path, monkeypatch):
    captured = _capture_attach(monkeypatch)
    worker.create_app(_flux_config(tmp_path, max_reference_images=2))
    assert captured["units"]["flux_2_dev_depth_int8"].attributes["max_reference_images"] == 2
    assert captured["units"]["flux_2_dev_depth_int8"].attributes["max_image_tokens"] == 3 * 4096


@pytest.mark.parametrize("value", [0, True, "4096", None])
def test_invalid_reference_token_capacity_stops_the_worker(tmp_path, monkeypatch, value):
    _capture_attach(monkeypatch)
    with pytest.raises(ValueError, match="max_image_tokens"):
        worker.create_app(_flux_config(tmp_path, max_reference_images=1, max_image_tokens=value))


def test_flux2_dev_is_not_labelled_apache(tmp_path, monkeypatch):
    captured = _capture_attach(monkeypatch)
    worker.create_app(_flux_config(tmp_path))
    assert captured["units"]["flux_2_dev_depth_int8"].attributes["license"] == "flux-non-commercial-license"


def test_an_unconfigured_unit_advertises_no_references(tmp_path, monkeypatch):
    captured = _capture_attach(monkeypatch)
    worker.create_app(_flux_config(tmp_path))
    assert "max_reference_images" not in captured["units"]["flux_2_dev_depth_int8"].attributes
    assert "max_image_tokens" not in captured["units"]["flux_2_dev_depth_int8"].attributes


def test_token_limit_requires_reference_support(tmp_path, monkeypatch):
    _capture_attach(monkeypatch)
    with pytest.raises(ValueError, match="requires max_reference_images"):
        worker.create_app(_flux_config(tmp_path, max_image_tokens=4096))


@pytest.mark.parametrize("value", [0, 5, True, "2", None])
def test_a_bad_configured_count_stops_the_worker(tmp_path, monkeypatch, value):
    _capture_attach(monkeypatch)
    with pytest.raises(ValueError, match="max_reference_images"):
        worker.create_app(_flux_config(tmp_path, max_reference_images=value))


def test_a_model_that_cannot_use_references_may_not_claim_to(tmp_path, monkeypatch):
    _capture_attach(monkeypatch)
    with pytest.raises(ValueError, match="cannot use reference images"):
        worker.create_app({**_legacy_config(tmp_path), "steps": 4, "max_reference_images": 1})


class _Runtime:
    def __init__(self, config):
        self.config, self.requests = config, []

    def generate(self, request, cancel=None):
        self.requests.append(copy.deepcopy(request))
        metrics = _runtime_metrics(self.config, request)
        if "reference_images" in request:
            metrics["reference_images"] = {"image_sha256": [r["sha256"] for r in request["reference_images"]]}
        return _nonblank((request["width"], request["height"])), metrics


@pytest.mark.parametrize("configured,sent,status,message", [
    ({}, 1, 422, "this worker cannot use reference_images"),
    ({"max_reference_images": 1}, 2, 422, "at most 1 reference_images, not 2"),
    ({"max_reference_images": 1, "max_image_tokens": 575}, 1, 422, "576 image tokens"),
    ({"max_reference_images": 1, "max_image_tokens": 576}, 1, 200, None),
    ({"max_reference_images": 2}, 2, 200, None),
    ({}, 0, 200, None),
])
def test_a_worker_uses_every_reference_or_refuses_by_name(tmp_path, monkeypatch, configured, sent, status, message):
    config = _flux_config(tmp_path, **configured)
    runtime = _Runtime(config)
    _attach_runtime(monkeypatch, runtime)
    monkeypatch.setattr(worker, "admit", lambda *a, **k: {"granted": True, "device_id": config["device_id"]})
    body = _worker_body(config)
    if sent:
        body["reference_images"] = [_picture((i * 90, 10, 10)) for i in range(sent)]
    response = TestClient(worker.create_app(config, runtime_factory=lambda *a, **k: runtime)).post(
        "/v1/images/generations", json=body, headers={"Authorization": "Bearer secret"})
    assert response.status_code == status, response.text
    if message:
        assert message in response.json()["detail"] and runtime.requests == []
    elif sent:
        assert response.json()["yakgrid"]["reference_images"]["image_sha256"] == [
            r["sha256"] for r in body["reference_images"]]
    else:
        assert "reference_images" not in response.json()["yakgrid"]
