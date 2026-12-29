"""Skill migration contracts, including explicit known compatibility gaps."""

import json

import jsonschema
import pytest
from conftest import FAKE_USER_ID, http_error, serving, validate_for_real

TYPE_UUID = "33333333-1111-4444-8888-123456789012"
PEER = "22222222-1111-4444-8888-123456789012"
START = "2026-10-05T12:00:00-07:00"
END = "2026-10-05T13:00:00-07:00"


def configure_schema(fake, base, version, fields):
    type_id = f"{base}/{TYPE_UUID}"
    fake.catalog.list.return_value = [{
        "id": type_id, "api_version": version, "recordable": True,
        "fulcra_userid": FAKE_USER_ID,
    }]
    schema = {"type": "object", "properties": {
        "sources": {"type": "array", "items": {"type": "string"}},
        "tags": {"type": "array", "items": {"type": "string", "format": "uuid"}},
        **fields,
    }}
    fake.catalog.schema.return_value = schema
    validate_for_real(fake)
    fake.records.upload.return_value = {"upload_id": "audit"}
    fake.tags.create_many.return_value = [{"id": TYPE_UUID}]
    return type_id


TIME = {"type": "string", "format": "date-time"}
NOTE = {"type": "string"}


@pytest.mark.parametrize("base,value,time", [
    ("MomentAnnotation", None, TIME),
    ("DurationAnnotation", None, {"type": "object", "required": ["start_time", "end_time"],
                                 "properties": {"start_time": TIME, "end_time": TIME}}),
    ("NumericAnnotation", "2.5", TIME),
    ("ScaleAnnotation", "3", TIME),
])
async def test_legacy_annotation_records_with_real_sdk_validation(call, fake_fulcra, base, value, time):
    fields = {"note": NOTE, "recorded_at": time}
    if value:
        fields["value"] = {"type": "number"}
    type_id = configure_schema(fake_fulcra, base, "v1alpha1", fields)
    args = {"data_type": type_id, "note": '{"body":"message"}',
            "start_time": START, "tags": ["audit"]}
    if base == "DurationAnnotation":
        args["end_time"] = END
    if value:
        args["value"] = value
    text = await call("record_data", args)
    assert text.startswith("Recorded 1 "), text
    target, rows, version = fake_fulcra.records.upload.call_args.args
    assert (target, version) == (base, "v1alpha1")
    assert rows[0]["sources"] == ["com.fulcradynamics.mcp", f"com.fulcradynamics.annotation.{TYPE_UUID}"]
    assert rows[0]["tags"] == [TYPE_UUID]
    assert rows[0]["note"] == args["note"]


@pytest.mark.parametrize("base,value,extra", [
    ("Event", None, {"note": NOTE}),
    ("Event", None, {"coord": {"type": "object", "required": ["body"],
                                "properties": {"body": NOTE}}}),
    ("Metric", "0", {"value": {"type": "number"}, "note": NOTE}),
    ("Metric", "4.5", {"value": {"type": "number"}, "note": NOTE}),
    ("Metric", "3", {"value": {"type": "number"}, "note": NOTE}),
])
async def test_v1_replacements_preserve_message_duration_and_metric_values(call, fake_fulcra, base, value, extra):
    type_id = configure_schema(fake_fulcra, base, "v1", {"start_time": TIME, "end_time": TIME, **extra})
    args = {"data_type": type_id, "start_time": START, "end_time": END, "tags": ["audit"]}
    if "coord" in extra:
        args["fields"] = {"coord": {"body": "message"}}
    else:
        args["note"] = "message"
    if value:
        args["value"] = value
    text = await call("record_data", args)
    assert text.startswith("Recorded 1 "), text
    target, rows, version = fake_fulcra.records.upload.call_args.args
    assert (target, version) == (type_id, "v1")
    assert "recorded_at" not in rows[0]
    assert rows[0]["start_time"] == START
    assert rows[0]["sources"] == ["com.fulcradynamics.mcp"]


@pytest.mark.parametrize("base", ["Event", "Metric"])
async def test_v1_peer_records_use_full_id_and_owner(call, monkeypatch, base):
    """through the real SDK: the peer's records, by the type's full id"""
    import httpx
    from conftest import real_sdk

    from fulcra_mcp import tools

    type_id = f"{base}/{TYPE_UUID}"
    requests = []

    def api_server(request):
        requests.append(request)
        if request.url.path == "/data/v1/catalog":
            return httpx.Response(200, json=[{
                "id": type_id, "api_version": "v1", "record_spec": {"type": base.lower()},
                "fulcra_userid": PEER,
            }])
        return httpx.Response(200, content=b'{"note":"hello"}\n')

    monkeypatch.setattr(tools, "get_async_fulcra_object", serving(lambda: real_sdk(api_server)))
    text = await call("get_records", {"data_type": type_id, "start_time": START,
                                      "end_time": END, "fulcra_userid": PEER})
    assert '"hello"' in text
    catalog, read = requests
    assert dict(catalog.url.params) == {"data_type": type_id, "fulcra_userid": PEER}
    assert read.url.path == "/data/v1/records"
    assert f'{{__name__="{type_id}"}}[3600s]' in read.url.params["q"]
    assert read.url.params["fulcra_userid"] == PEER


@pytest.mark.parametrize("tool", ["archive_data_type", "restore_data_type"])
async def test_legacy_bare_uuid_lifecycle_still_supported(call, fake_fulcra, tool):
    fake_fulcra.data_types.restore_annotation.return_value = {"id": TYPE_UUID}
    text = await call(tool, {"data_type": TYPE_UUID})
    assert text.startswith("Archived" if tool.startswith("archive") else "Restored")
    method = fake_fulcra.data_types.delete_annotation if tool.startswith("archive") else fake_fulcra.data_types.restore_annotation
    method.assert_called_once_with(TYPE_UUID)


@pytest.mark.xfail(strict=True, reason="BooleanAnnotation's live base schema is numeric; JSON booleans are rejected before upload")
@pytest.mark.parametrize("value", ["true", "false"])
async def test_legacy_boolean_values_remain_recordable(call, fake_fulcra, value):
    type_id = configure_schema(fake_fulcra, "BooleanAnnotation", "v1alpha1", {
        "value": {"type": "number"}, "recorded_at": TIME,
    })
    text = await call("record_data", {"data_type": type_id, "value": value, "start_time": START})
    assert text.startswith("Recorded 1 "), text


@pytest.mark.parametrize("base", ["Event", "Metric"])
async def test_shared_v1_catalog_schema_uses_owner(call, fake_fulcra, base):
    type_id = f"{base}/{TYPE_UUID}"
    fake_fulcra.catalog.list.return_value = [{
        "id": type_id, "api_version": "v1", "class": base.lower(),
        "fulcra_userid": PEER, "categories": ["shared_type"], "recordable": False,
    }]
    def schema(data_type, version, fulcra_userid=None):
        if fulcra_userid != PEER:
            raise http_error(404)
        return {"properties": {"note": NOTE}}
    fake_fulcra.catalog.schema.side_effect = schema
    text = await call("get_data_catalog", {"data_type": type_id})
    assert text.startswith("Available data types"), text
    entries = [e for g in json.loads(text[text.index("{"):]).values() for e in g]
    assert entries[0]["fields"] == {"note": "string"}
    assert entries[0]["recordable"] is False
    fake_fulcra.catalog.schema.assert_called_once_with(type_id, "v1", fulcra_userid=PEER)


async def test_shared_catalog_preserves_owner(call, fake_fulcra):
    fake_fulcra.catalog.list.return_value = [{
        "id": f"Event/{TYPE_UUID}", "api_version": "v1", "class": "event",
        "fulcra_userid": PEER, "categories": ["shared_type"], "recordable": False,
    }]
    text = await call("get_data_catalog")
    entries = [e for g in json.loads(text[text.index("{"):]).values() for e in g]
    assert entries[0]["fulcra_userid"] == PEER


async def test_catalog_exposes_nested_message_schema(call, fake_fulcra):
    type_id = f"Event/{TYPE_UUID}"
    fake_fulcra.catalog.list.return_value = [{"id": type_id, "api_version": "v1", "class": "event"}]
    fake_fulcra.catalog.schema.return_value = {
        "properties": {"coord": {"type": "object", "required": ["body"],
                                   "properties": {"body": NOTE}}}, "required": ["coord"],
    }
    text = await call("get_data_catalog", {"data_type": type_id})
    assert '"body"' in text and '"required"' in text


@pytest.mark.xfail(strict=True, raises=(jsonschema.ValidationError, jsonschema.SchemaError),
                   reason="catalog field summaries discard nullability and rewrite union types")
@pytest.mark.parametrize("field,value", [
    ({"anyOf": [{"type": "integer", "minimum": 1}, {"type": "null"}]}, None),
    ({"type": ["string", "null"], "minLength": 1}, None),
    ({"type": ["string", "number"], "enum": ["pending", 1]}, 1),
])
async def test_catalog_field_rules_preserve_valid_values(call, fake_fulcra, field, value):
    type_id = f"Event/{TYPE_UUID}"
    fake_fulcra.catalog.list.return_value = [{"id": type_id, "api_version": "v1", "class": "event"}]
    fake_fulcra.catalog.schema.return_value = {
        "properties": {"state": field}, "required": ["state"],
    }
    jsonschema.validate(value, field)
    text = await call("get_data_catalog", {"data_type": type_id})
    [entry] = [e for g in json.loads(text[text.index("{"):]).values() for e in g]
    assert entry["required_fields"] == ["state"]
    # Fields with constraints are documented as JSON Schema, so they must
    # remain valid schemas accepting the original field's valid values.
    jsonschema.validate(value, entry["fields"]["state"])


@pytest.mark.parametrize("tool", ["archive_data_type", "restore_data_type"])
@pytest.mark.parametrize("data_type", [
    f"Event/{TYPE_UUID}/unexpected",
    f"Metric/{TYPE_UUID}x",
    f"MomentAnnotation/{TYPE_UUID}/unexpected",
    f"BooleanAnnotation/{TYPE_UUID}x",
    f"NotAType/{TYPE_UUID}",
    f"/{TYPE_UUID}",
])
async def test_malformed_lifecycle_ids_do_not_mutate_types(call, fake_fulcra, tool, data_type):
    fake_fulcra.data_types.update.return_value = {"id": f"Event/{TYPE_UUID}"}
    text = await call(tool, {"data_type": data_type})
    assert "not a valid ID" in text or "not a user-defined data type ID" in text, text
    fake_fulcra.data_types.update.assert_not_called()
    fake_fulcra.data_types.archive.assert_not_called()
    fake_fulcra.data_types.restore.assert_not_called()
    fake_fulcra.data_types.delete_annotation.assert_not_called()
    fake_fulcra.data_types.restore_annotation.assert_not_called()


@pytest.mark.parametrize("tool", ["archive_data_type", "restore_data_type"])
async def test_annotation_lifecycle_uses_its_uuid(call, fake_fulcra, tool):
    fake_fulcra.data_types.restore_annotation.return_value = {"id": TYPE_UUID}
    text = await call(tool, {"data_type": f"MomentAnnotation/{TYPE_UUID}"})
    assert text.startswith("Archived" if tool.startswith("archive") else "Restored"), text
    method = fake_fulcra.data_types.delete_annotation if tool.startswith("archive") else fake_fulcra.data_types.restore_annotation
    method.assert_called_once_with(TYPE_UUID)
