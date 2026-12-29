"""Happy-path contract tests: every tool reaches the SDK method it depends on.

The `fake_fulcra` fixture is autospec'd against `AsyncFulcraAPI`, so
each case here fails if a future SDK release renames a method or changes its
signature. That is the gap that let MCP 0.3.0 ship calling a method fulcra-api
0.1.42 no longer had. Behavioural detail belongs in test_tool_quality.py; these
only pin the tool -> SDK wiring.
"""

import json

import pytest
from conftest import FAKE_USER_ID

START = "2026-08-01T00:00:00-07:00"
END = "2026-08-02T00:00:00-07:00"
ANN_UUID = "6a0d0d5e-2b7a-4f5c-9c0e-3a3f1b2c4d5e"
FILE_RECORD = {"id": "v1", "name": "a.txt", "path": "/", "size": 5}


async def test_set_contact_identifier(call, fake_fulcra):
    from fulcra_mcp.contact_identifier import write_contact_identifier
    type_id = f'MomentAnnotation/{ANN_UUID}'
    before = {'id': type_id, 'fulcra_userid': FAKE_USER_ID, 'name': 'Mesh Outbox', 'description': 'Prose'}
    description = write_contact_identifier('Prose', 'Trip')
    fake_fulcra.catalog.resolve.side_effect = [[before], [{**before, 'description': description}]]
    row = {**before, 'id': ANN_UUID, 'annotation_type': 'moment', 'spec': None, 'measurement_spec': None, 'tags': []}
    fake_fulcra.fulcra_api.side_effect = [json.dumps(row), b'ignored PUT response', json.dumps({**row, 'description': description})]
    text = await call('set_contact_identifier', {'data_type': type_id, 'identifier': 'Trip'})
    assert json.loads(text)['verified'] is True
    fake_fulcra.data_types.update.assert_not_called()
    body = {k: row[k] for k in ('name', 'description', 'annotation_type', 'spec', 'measurement_spec', 'tags')}
    body['description'] = description
    fake_fulcra.fulcra_api.assert_any_call('/user/v1alpha1/annotation/' + ANN_UUID, method='PUT', data=body, authenticated=True)
    fake_fulcra.catalog.resolve.assert_called_with(type_id, fulcra_userid=FAKE_USER_ID)


async def test_create_data_type(call, fake_fulcra):
    fake_fulcra.data_types.create_annotation.return_value = {"id": ANN_UUID, "name": "weight"}
    text = await call(
        "create_data_type",
        {
            "base_type": "numeric",
            "name": "weight",
            "unit": "kg",
            "default_value": "1.5",
        },
    )
    kwargs = fake_fulcra.data_types.create_annotation.call_args.kwargs
    assert kwargs["annotation_type"] == "numeric"
    assert kwargs["unit"] == "kg"
    assert kwargs["value"] == 1.5
    assert text.startswith(f"Created data type NumericAnnotation/{ANN_UUID}")


V1_UUID = "df10403a-2115-4254-9e49-e48ca0af6f5d"


def _v1_spec(type_id: str, record_spec: dict) -> dict:
    """a v1 data type spec as the API returns it"""
    return {"id": type_id, "api_version": "v1", "record_spec": record_spec}


async def test_create_v1_event_data_type(call, fake_fulcra):
    type_id = f"Event/{V1_UUID}"
    fields = {"properties": {"mood": {"type": "string"}}, "required": ["mood"]}
    fake_fulcra.data_types.create.return_value = _v1_spec(
        type_id,
        {
            "type": "event",
            "schema": json.dumps(
                {"properties": {"id": {"type": "string"}, "mood": {"type": "string"}}}
            ),
        },
    )
    text = await call(
        "create_data_type",
        {
            "base_type": "event",
            "name": "Check-in",
            "description": "How I feel",
            "fields": fields,
        },
    )
    fake_fulcra.data_types.create.assert_called_once_with(
        {"id": "Event", "api_version": "v1"},
        "Check-in",
        description="How I feel",
        unit=None,
        aggregation=None,
        scale=None,
        value_map=None,
        fields_schema=fields,
    )
    fake_fulcra.data_types.create_annotation.assert_not_called()
    assert text.startswith(f"Created data type {type_id}: ")
    created = json.loads(text.split(": ", 1)[1])
    # the merged record schema is summarized as the type's own fields
    assert "schema" not in created["record_spec"]
    assert created["fields"] == {"mood": "string"}


async def test_create_v1_metric_data_type(call, fake_fulcra):
    type_id = f"Metric/{V1_UUID}"
    fake_fulcra.data_types.create.return_value = _v1_spec(type_id, {"type": "metric"})
    text = await call(
        "create_data_type",
        {
            "base_type": "metric",
            "name": "Caffeine",
            "description": "Caffeine intake",
            "unit": "mg",
            "metric_kind": "cumulative",
            "scale": {"min": 0, "max": 500},
            "value_map": {"0": "none"},
        },
    )
    fake_fulcra.data_types.create.assert_called_once_with(
        {"id": "Metric", "api_version": "v1"},
        "Caffeine",
        description="Caffeine intake",
        unit="mg",
        aggregation="cumulative",
        # the server doesn't default the step, so the tool does
        scale={"step": 1, "min": 0, "max": 500},
        value_map={0: "none"},  # the tool turns JSON's string keys into numbers
        fields_schema=None,
    )
    assert text.startswith(f"Created data type {type_id}: ")


@pytest.mark.parametrize("base_type", ["Event", "Metric"])
@pytest.mark.parametrize(
    "tool,deprecated", [("archive_data_type", True), ("restore_data_type", False)]
)
async def test_archive_and_restore_v1_data_type(
    call, fake_fulcra, base_type, tool, deprecated
):
    type_id = f"{base_type}/{V1_UUID}"
    method = getattr(fake_fulcra.data_types, "archive" if deprecated else "restore")
    method.return_value = _v1_spec(type_id, {})
    text = await call(tool, {"data_type": type_id})
    method.assert_called_once_with(base_type, V1_UUID)
    fake_fulcra.data_types.delete_annotation.assert_not_called()
    fake_fulcra.data_types.restore_annotation.assert_not_called()
    verb = "Archived" if deprecated else "Restored"
    assert text.startswith(f"{verb} data type {type_id}")


async def test_archive_annotation_data_type(call, fake_fulcra):
    text = await call(
        "archive_data_type", {"data_type": f"MomentAnnotation/{ANN_UUID}"}
    )
    fake_fulcra.data_types.delete_annotation.assert_called_once_with(ANN_UUID)
    fake_fulcra.data_types.update.assert_not_called()
    fake_fulcra.data_types.archive.assert_not_called()
    fake_fulcra.data_types.restore.assert_not_called()
    assert text.startswith("Archived data type")


async def test_restore_data_type(call, fake_fulcra):
    fake_fulcra.data_types.restore_annotation.return_value = {"id": ANN_UUID}
    text = await call(
        "restore_data_type", {"data_type": f"MomentAnnotation/{ANN_UUID}"}
    )
    fake_fulcra.data_types.restore_annotation.assert_called_once_with(ANN_UUID)
    assert text.startswith("Restored data type")


async def test_record_data_write_path(call, fake_fulcra):
    type_id = f"MomentAnnotation/{ANN_UUID}"
    fake_fulcra.catalog.list.return_value = [
        {"id": type_id, "api_version": "v1alpha1", "recordable": True}
    ]
    fake_fulcra.tags.create_many.return_value = [{"id": "tag-1", "name": "work"}]
    fake_fulcra.records.validate.return_value = []
    fake_fulcra.records.upload.return_value = {"upload_id": "up-1"}

    text = await call(
        "record_data",
        {"data_type": type_id, "note": "hi", "start_time": START, "tags": ["work"]},
    )

    fake_fulcra.tags.create_many.assert_called_once_with(["work"])
    (base, records, version), _ = fake_fulcra.records.validate.call_args
    assert (base, version) == ("MomentAnnotation", "v1alpha1")
    fake_fulcra.records.upload.assert_called_once_with(base, records, version)
    record = records[0]
    assert record["note"] == "hi"
    assert record["tags"] == ["tag-1"]
    assert f"com.fulcradynamics.annotation.{ANN_UUID}" in record["sources"]
    assert "recorded_at" in record
    assert "upload ID up-1" in text


async def test_get_data_catalog(call, fake_fulcra):
    fake_fulcra.catalog.list.return_value = [
        {
            "id": "heart_rate",
            "name": "Heart Rate",
            "api_version": "v0",
            "class": "metric",
            "queryable": True,
        }
    ]
    text = await call("get_data_catalog")
    fake_fulcra.catalog.list.assert_called_once_with(
        data_type=None, category=None, fulcra_userid=None
    )
    assert "heart_rate" in text


@pytest.mark.parametrize(
    "level,method",
    [
        ("cycles", "sleep_cycles_rows"),
        ("stages", "sleep_stages_rows"),
        ("aggregate", "sleep_agg_rows"),
    ],
)
async def test_get_sleep_levels(call, fake_fulcra, level, method):
    getattr(fake_fulcra, method).return_value = [{"minutes": 420}]
    text = await call(
        "get_sleep", {"start_time": START, "end_time": END, "level": level}
    )
    assert getattr(fake_fulcra, method).call_count == 1
    assert text.startswith(f"Sleep {level} ")
    assert json.loads(text[text.index("[") :]) == [{"minutes": 420}]


async def test_get_location_over_a_range(call, fake_fulcra):
    fake_fulcra.location_time_series.return_value = [{"lat": 1.0, "lon": 2.0}]
    text = await call("get_location", {"start_time": START, "end_time": END})
    kwargs = fake_fulcra.location_time_series.call_args.kwargs
    assert kwargs["look_back"] == 14400
    assert kwargs["sample_rate"] == 900
    assert kwargs["reverse_geocode"] is False
    assert kwargs["fulcra_userid"] is None
    assert text.startswith("Location time series from ")
    assert '"lat": 1.0' in text
    fake_fulcra.location_at_time.assert_not_called()


async def test_get_location_at_a_moment(call, fake_fulcra):
    fake_fulcra.location_at_time.return_value = [{"latitude_degrees": 1.0}]
    text = await call("get_location", {"time": START})
    kwargs = fake_fulcra.location_at_time.call_args.kwargs
    assert kwargs["window_size"] == 14400
    assert kwargs["include_after"] is True
    assert kwargs["reverse_geocode"] is True
    assert kwargs["fulcra_userid"] is None
    assert text.startswith("Location info at ")
    assert '"latitude_degrees": 1.0' in text
    fake_fulcra.location_time_series.assert_not_called()


CALENDARS = [
    {"calendar_id": "c1", "calendar_name": "Work", "calendar_source_name": "iCloud"}
]


async def test_get_calendar_events_without_a_range_lists_calendars(call, fake_fulcra):
    fake_fulcra.calendars.return_value = CALENDARS
    text = await call("get_calendar_events")
    fake_fulcra.calendars.assert_called_once_with(fulcra_userid=None)
    fake_fulcra.calendar_events.assert_not_called()
    assert text.startswith("Calendars by source: ")
    assert json.loads(text.removeprefix("Calendars by source: ")) == {
        "iCloud": [{"id": "c1", "name": "Work"}]
    }


async def test_get_calendar_events_by_calendar_name(call, fake_fulcra):
    fake_fulcra.calendars.return_value = CALENDARS
    fake_fulcra.calendar_events.return_value = [
        {"calendar_id": "c1", "title": "Standup"}
    ]
    text = await call(
        "get_calendar_events",
        {"start_time": START, "end_time": END, "calendars": ["work"]},
    )
    assert fake_fulcra.calendar_events.call_args.kwargs["calendar_ids"] == ["c1"]
    assert "Standup" in text and '"calendar_name": "Work"' in text


async def test_list_files_versions(call, fake_fulcra):
    fake_fulcra.files.resolve.return_value = [FILE_RECORD]
    text = await call("list_files", {"path": "a.txt", "include_versions": True})
    fake_fulcra.files.resolve.assert_called_once_with(
        "/a.txt", all_versions=True, fulcra_userid=None
    )
    assert text.startswith("Versions of /a.txt")


async def test_list_files_falls_back_to_single_file(call, fake_fulcra):
    fake_fulcra.files.list.return_value = {"folders": [], "files": []}
    fake_fulcra.files.resolve.return_value = [FILE_RECORD]
    text = await call("list_files", {"path": "a.txt"})
    fake_fulcra.files.resolve.assert_called_once_with("/a.txt", fulcra_userid=None)
    assert '"name": "a.txt"' in text


async def test_write_file(call, fake_fulcra):
    fake_fulcra.files.upload.return_value = {"file": FILE_RECORD}
    text = await call("write_file", {"path": "a.txt", "content": "hello"})
    fake_fulcra.files.upload.assert_called_once_with(b"hello", "text/plain", 5, "/a.txt")
    assert text.startswith("Wrote /a.txt")


async def test_delete_file(call, fake_fulcra):
    fake_fulcra.files.resolve.return_value = [FILE_RECORD]
    text = await call("delete_file", {"path": "a.txt"})
    fake_fulcra.files.delete.assert_called_once_with("v1")
    assert text == "Deleted /a.txt (version v1)."


async def test_restore_file(call, fake_fulcra):
    fake_fulcra.files.get_version.return_value = FILE_RECORD
    fake_fulcra.files.restore.return_value = {**FILE_RECORD, "id": "v2"}
    text = await call("restore_file", {"version_id": "v1"})
    fake_fulcra.files.get_version.assert_called_once_with("v1")
    fake_fulcra.files.restore.assert_called_once_with("v1")
    assert text.startswith("Restored /a.txt")


async def test_list_shares_incoming(call, fake_fulcra):
    fake_fulcra.shares.list_incoming.return_value = [
        {"datashare_id": "d1", "grant_type": "user", "sharing_fulcra_userid": "u2"},
        {"datashare_id": "self", "grant_type": "self"},
    ]
    text = await call("list_shares", {"direction": "incoming"})
    fake_fulcra.shares.list_incoming.assert_called_once_with()
    fake_fulcra.shares.list_outgoing.assert_not_called()
    payload = json.loads(text[len("Shares: ") :])
    assert payload["own_fulcra_userid"] == FAKE_USER_ID
    assert [s["datashare_id"] for s in payload["incoming"]] == ["d1"]


def test_the_server_calls_no_deprecated_sdk_method():
    """fulcra-api marks what it is retiring with ``@deprecated``. The server
    uses the namespaced calls instead (``client.catalog.resolve`` and so on);
    fakes never warn, so look at the code itself."""
    import ast
    import pathlib

    import fulcra_api.connections
    import fulcra_api.data_type_management
    import fulcra_api.records
    from fulcra_api.client import AsyncFulcraAPI

    def deprecated(owner):
        return {name for name in dir(owner) if getattr(getattr(owner, name, None), "__deprecated__", None)}

    client_methods = deprecated(AsyncFulcraAPI)
    helpers = {
        module.__name__.rsplit(".", 1)[1]: deprecated(module)
        for module in (fulcra_api.connections, fulcra_api.data_type_management, fulcra_api.records)
    }
    assert client_methods and all(helpers.values()), "fulcra-api no longer marks deprecations"
    package = pathlib.Path(__file__).parent.parent / "fulcra_mcp"
    our_modules = {path.stem for path in package.rglob("*.py")} | {"tools", "self", "cls"}

    found = []
    for path in package.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            receiver = node.func.value
            name = receiver.id if isinstance(receiver, ast.Name) else None
            method = node.func.attr
            if name in helpers and method in helpers[name]:
                found.append(f"{path.name}:{node.lineno} {name}.{method}()")
            # a flat call is on the client itself (``fulcra.x()``), not a namespace
            elif method in client_methods and name is not None and name not in our_modules:
                found.append(f"{path.name}:{node.lineno} .{method}()")
    assert found == []
